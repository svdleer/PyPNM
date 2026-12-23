"""High-detail matplotlib rendering of one OFDMA channel's Dynamic IUC data (PNG, base64)."""
from __future__ import annotations

import base64
import io
from typing import Any

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.colors import LinearSegmentedColormap, TwoSlopeNorm
from matplotlib.figure import Figure

PURPLE, MAGENTA, ORANGE, GOLD = "#4b126b", "#8e1f78", "#f36f21", "#ffd36b"
INK, GRID = "#28283a", "#d9d3de"
BRAND_CMAP = LinearSegmentedColormap.from_list("vfz", [PURPLE, MAGENTA, ORANGE, GOLD])
LINE_COLOURS = ["#4b126b", "#8e1f78", "#f36f21", "#1b998b", "#2e86ab", "#c44536", "#7a9e3b", "#6d597a"]


def _arr(values: list[Any]) -> np.ndarray:
    return np.array([np.nan if v is None else float(v) for v in values], dtype=float)


def _style(ax) -> None:
    ax.set_facecolor("#fbf9fc")
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
    ax.tick_params(colors=INK, labelsize=8)
    ax.grid(True, color=GRID, linewidth=0.5, alpha=0.7)


def render_channel_png(channel: dict[str, Any], meta: dict[str, Any] | None = None) -> str:
    meta = meta or {}
    slots = np.array(channel.get("mini_slots") or [], dtype=float)
    if slots.size == 0:
        raise ValueError("no mini-slot data to plot")
    n = slots.size
    mer = _arr(channel.get("mer_db") or [None] * n)
    iucs = channel.get("iucs") or []
    freq = channel.get("freq_mhz")
    summary = channel.get("summary") or {}

    fig = Figure(figsize=(14, 11.5), dpi=120, facecolor="white")
    FigureCanvasAgg(fig)
    rows = 4 if iucs else 1
    ratios = [3.0, 2.4, 1.9, 2.2][:rows]
    gs = fig.add_gridspec(rows, 2, width_ratios=[40, 1], height_ratios=ratios, hspace=0.42, wspace=0.03,
                          left=0.115, right=0.95, top=0.835, bottom=0.06)

    title = f"Dynamic IUC · {meta.get('cmts', '')} · ifIndex {channel.get('ifindex')}"
    if channel.get("description"):
        title += f" ({channel['description']})"
    fig.text(0.04, 0.967, title, fontsize=15, fontweight="bold", color=PURPLE)
    sub = f"modem {meta.get('mac', '')} · {n} mini-slots · {len(iucs)} IUC · read {meta.get('fetched_at', '')}"
    if freq:
        sub += f" · {freq[0]:.1f}–{freq[-1]:.1f} MHz (approx.)"
    fig.text(0.04, 0.943, sub, fontsize=9.5, color=INK)

    # 1) MER per mini-slot ----------------------------------------------------
    ax = fig.add_subplot(gs[0, 0])
    _style(ax)
    ax.fill_between(slots, mer, np.nanmin(mer) - 1 if np.isfinite(mer).any() else 0, color=MAGENTA, alpha=0.13, linewidth=0)
    ax.plot(slots, mer, color=PURPLE, linewidth=1.5, label="MER per mini-slot")
    if np.isfinite(mer).any():
        avg = float(np.nanmean(mer))
        ax.axhline(avg, color=ORANGE, linewidth=1.0, linestyle="--", label=f"average {avg:.1f} dB")
        worst = int(np.nanargmin(mer))
        ax.scatter([slots[worst]], [mer[worst]], color="#c44536", zorder=5, s=36,
                   label=f"worst {mer[worst]:.1f} dB @ slot {int(slots[worst])}")
    if np.isfinite(mer).any():
        lo, hi = float(np.nanmin(mer)), float(np.nanmax(mer))
        if hi - lo < 3:   # no impairment: show it as such instead of magnifying the noise
            ax.set_ylim(lo - 6, hi + 6)
            ax.text(0.5, 0.86, f"No impairment visible: MER stays within {lo:.1f}–{hi:.1f} dB",
                    transform=ax.transAxes, ha="center", va="center", fontsize=10, color="#146c43",
                    bbox=dict(boxstyle="round,pad=0.4", fc="white", ec="#198754", alpha=0.95))
    ax.set_ylabel("MER (dB)", color=INK)
    ax.set_title("Upstream MER per mini-slot", loc="left", fontsize=11, color=INK, fontweight="bold", pad=34)
    ax.legend(loc="lower right", fontsize=8, frameon=False, ncol=3)
    ax.set_xlim(slots[0] - 0.5, slots[-1] + 0.5)
    ax.set_xlabel("Mini-slot", color=INK, fontsize=8)
    if freq:
        f0, f1 = float(freq[0]), float(freq[-1])
        step = (f1 - f0) / max(slots[-1] - slots[0], 1.0)
        top = ax.secondary_xaxis("top", functions=(
            lambda x: f0 + (np.asarray(x, dtype=float) - slots[0]) * step,
            lambda f: slots[0] + (np.asarray(f, dtype=float) - f0) / step))
        top.set_xlabel("Frequency (MHz, approx.)", fontsize=8, color=INK)
        top.tick_params(labelsize=8, colors=INK)
    cb_ax = fig.add_subplot(gs[0, 1])
    cb_ax.axis("off")

    if iucs:
        labels = [f"IUC {i['iuc_id']} · {i.get('dominant_mod') or '?'}" for i in iucs]
        extent = (slots[0] - 0.5, slots[-1] + 0.5, len(iucs) - 0.5, -0.5)

        # 2) active modulation heatmap ------------------------------------------
        act = np.vstack([_arr(i["act_bits"]) for i in iucs])
        ax2 = fig.add_subplot(gs[1, 0], sharex=ax)
        _style(ax2)
        ax2.grid(False)
        vmin = np.nanmin(act) if np.isfinite(act).any() else 1
        vmax = np.nanmax(act) if np.isfinite(act).any() else 12
        im = ax2.imshow(np.ma.masked_invalid(act), aspect="auto", cmap=BRAND_CMAP, extent=extent,
                        vmin=max(1, vmin - 0.5), vmax=vmax + 0.5, interpolation="nearest")
        ax2.set_yticks(range(len(iucs)))
        ax2.set_yticklabels(labels, fontsize=8)
        ax2.set_title("Active modulation (bits/symbol) per IUC and mini-slot (white = not reported by the CMTS)", loc="left", fontsize=11,
                      color=INK, fontweight="bold")
        cax = fig.add_subplot(gs[1, 1])
        cb = fig.colorbar(im, cax=cax)
        cb.set_ticks(sorted({int(v) for v in np.unique(act[np.isfinite(act)])}))
        cb.ax.tick_params(labelsize=7)
        cb.set_label("bits", fontsize=7)

        # 3) dynamic changes: active minus configured -----------------------------
        cfg = np.vstack([_arr(i["config_bits"]) for i in iucs])
        delta = act - cfg
        ax3 = fig.add_subplot(gs[2, 0], sharex=ax)
        _style(ax3)
        ax3.grid(False)
        limit = max(1.0, float(np.nanmax(np.abs(delta))) if np.isfinite(delta).any() else 1.0)
        im3 = ax3.imshow(np.ma.masked_invalid(delta), aspect="auto", cmap="RdBu", extent=extent,
                         norm=TwoSlopeNorm(vmin=-limit, vcenter=0, vmax=limit), interpolation="nearest")
        ax3.set_yticks(range(len(iucs)))
        ax3.set_yticklabels([f"IUC {i['iuc_id']} ({i['changed_count']} changed)" for i in iucs], fontsize=8)
        ax3.set_title("Dynamic change: active − configured bit loading (red = lowered by the CMTS, blue = raised)",
                      loc="left", fontsize=11, color=INK, fontweight="bold")
        cax3 = fig.add_subplot(gs[2, 1])
        cb3 = fig.colorbar(im3, cax=cax3)
        cb3.ax.tick_params(labelsize=7)
        cb3.set_label("Δ bits", fontsize=7)
        if not np.nansum(np.abs(delta)):
            ax3.text(0.5, 0.5, "No dynamic changes: active bit loading equals the configured profile on every mini-slot",
                     transform=ax3.transAxes, ha="center", va="center", fontsize=10, color="#146c43",
                     bbox=dict(boxstyle="round,pad=0.4", fc="white", ec="#198754", alpha=0.95))

        # 4) FEC ------------------------------------------------------------------
        ax4 = fig.add_subplot(gs[3, 0], sharex=ax)
        _style(ax4)
        any_fec = False
        for k, iuc in enumerate(iucs):
            colour = LINE_COLOURS[k % len(LINE_COLOURS)]
            cfec, ufec = _arr(iuc["cfec"]), _arr(iuc["ufec"])
            if np.nansum(cfec) > 0:
                ax4.plot(slots, cfec, color=colour, linewidth=1.1, label=f"IUC {iuc['iuc_id']} corrected")
                any_fec = True
            if np.nansum(ufec) > 0:
                ax4.plot(slots, ufec, color=colour, linewidth=1.4, linestyle=":", label=f"IUC {iuc['iuc_id']} uncorrected")
                any_fec = True
        ax4.set_title("FEC statistics per mini-slot (corrected solid · uncorrected dotted)", loc="left",
                      fontsize=11, color=INK, fontweight="bold")
        ax4.set_ylabel("FEC rate", color=INK)
        ax4.set_xlabel("Mini-slot", color=INK, fontsize=8)
        if any_fec:
            ax4.legend(fontsize=7, frameon=False, ncol=4, loc="upper right")
        else:
            ax4.text(0.5, 0.5, "No FEC errors: corrected and uncorrected rates are 0.0 on every mini-slot",
                     transform=ax4.transAxes, ha="center", va="center", fontsize=10, color="#146c43",
                     bbox=dict(boxstyle="round,pad=0.4", fc="white", ec="#198754", alpha=0.95))
            ax4.set_ylim(-0.1, 1.0)
        fig.add_subplot(gs[3, 1]).axis("off")

    stats = []
    if summary.get("mer_min") is not None:
        stats.append(f"MER min {summary['mer_min']:.1f} / avg {summary['mer_avg']:.1f} / max {summary['mer_max']:.1f} dB")
    stats.append(f"{summary.get('changed_mini_slots', 0)} mini-slots with a dynamic change")
    fig.text(0.04, 0.921, "  ·  ".join(stats), fontsize=9.5, color=MAGENTA, fontweight="bold")

    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", facecolor="white")
    return base64.b64encode(buffer.getvalue()).decode("ascii")
