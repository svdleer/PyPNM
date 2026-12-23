"""High-detail matplotlib rendering of one downstream OFDM channel's subcarrier modulation (PNG, base64)."""
from __future__ import annotations

import base64
import io
from typing import Any

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.colors import LinearSegmentedColormap
from matplotlib.figure import Figure

from .service import expand_bits

PURPLE, MAGENTA, ORANGE, GOLD = "#4b126b", "#8e1f78", "#f36f21", "#ffd36b"
INK, GRID, GREEN = "#28283a", "#d9d3de", "#198754"
BRAND_CMAP = LinearSegmentedColormap.from_list("vfz", [PURPLE, MAGENTA, ORANGE, GOLD])
LINE_COLOURS = ["#4b126b", "#f36f21", "#1b998b", "#2e86ab", "#c44536", "#7a9e3b", "#6d597a", "#e0a800"]


def _style(ax) -> None:
    ax.set_facecolor("#fbf9fc")
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
    ax.tick_params(colors=INK, labelsize=8)
    ax.grid(True, color=GRID, linewidth=0.5, alpha=0.7)


def _note(ax, text: str, y: float = 0.5) -> None:
    ax.text(0.5, y, text, transform=ax.transAxes, ha="center", va="center", fontsize=10, color="#146c43",
            bbox=dict(boxstyle="round,pad=0.4", fc="white", ec=GREEN, alpha=0.95))


def render_channel_png(channel: dict[str, Any], meta: dict[str, Any] | None = None) -> str:
    meta = meta or {}
    geometry = channel.get("geometry") or {}
    profiles = channel.get("profiles") or []
    if not profiles:
        raise ValueError("no profile data to plot")
    modem_profiles = set(channel.get("modem_profiles") or [])
    current = channel.get("current_profile")

    zero_hz = geometry.get("zero_hz")
    step_hz = (geometry.get("spacing_khz") or 0) * 1000
    have_freq = zero_hz is not None and step_hz > 0

    per_profile = {p["profile_id"]: expand_bits(p["ranges"]) for p in profiles}
    all_sc = sorted({sc for bits in per_profile.values() for sc in bits})
    if not all_sc:
        raise ValueError("profiles have no subcarriers")
    lo_sc, hi_sc = all_sc[0], all_sc[-1]
    sc_axis = np.arange(lo_sc, hi_sc + 1)
    x = (zero_hz + sc_axis * step_hz) / 1e6 if have_freq else sc_axis.astype(float)
    xlabel = "Frequency (MHz)" if have_freq else "Subcarrier"

    matrix = np.full((len(profiles), sc_axis.size), np.nan)
    for row, p in enumerate(profiles):
        bits = per_profile[p["profile_id"]]
        for sc, v in bits.items():
            matrix[row, sc - lo_sc] = v

    fig = Figure(figsize=(14, 12.5), dpi=120, facecolor="white")
    FigureCanvasAgg(fig)
    gs = fig.add_gridspec(4, 2, width_ratios=[40, 1], height_ratios=[2.6, 2.2, 1.7, 2.0], hspace=0.52, wspace=0.03,
                          left=0.115, right=0.95, top=0.865, bottom=0.055)

    title = f"Downstream OFDM subcarrier modulation · {meta.get('cmts', '')} · ifIndex {channel.get('ifindex')}"
    fig.text(0.04, 0.967, title, fontsize=15, fontweight="bold", color=PURPLE)
    sub = [f"modem {meta.get('mac', '')}"]
    if geometry.get("channel_id") is not None:
        sub.append(f"channel {geometry['channel_id']}")
    if have_freq:
        sub.append(f"{x[0]:.1f}–{x[-1]:.1f} MHz")
    sub.append(f"{geometry.get('spacing_khz', '?')} kHz spacing · {len(profiles)} profiles · read {meta.get('fetched_at', '')}")
    fig.text(0.04, 0.943, " · ".join(sub), fontsize=9.5, color=INK)
    tags = []
    if modem_profiles:
        tags.append("modem profiles: " + ", ".join(str(i) for i in sorted(modem_profiles)))
    if current is not None:
        tags.append(f"current profile: {current}")
    if tags:
        fig.text(0.04, 0.921, "  ·  ".join(tags), fontsize=9.5, color=MAGENTA, fontweight="bold")

    # 1) bits/symbol per profile over frequency ----------------------------------
    ax = fig.add_subplot(gs[0, 0])
    _style(ax)
    for k, p in enumerate(profiles):
        pid = p["profile_id"]
        highlighted = pid in modem_profiles or pid == current
        ax.step(x, matrix[k], where="mid", color=LINE_COLOURS[k % len(LINE_COLOURS)],
                linewidth=2.2 if highlighted else 1.3, alpha=1.0 if highlighted or not modem_profiles else 0.7,
                label=f"profile {pid}{' ★' if pid == current else ''}")
    ax.set_ylabel("Bits per symbol", color=INK)
    ax.set_xlabel(xlabel, color=INK, fontsize=8)
    ax.set_title("Bit loading per subcarrier", loc="left", fontsize=11, color=INK, fontweight="bold")
    ax.set_xlim(x[0], x[-1])
    finite = matrix[np.isfinite(matrix)]
    if finite.size:
        ax.set_ylim(max(0, finite.min() - 1), finite.max() + 1.2)
    ax.legend(loc="lower right", fontsize=8, frameon=False, ncol=min(6, len(profiles)))
    flat = all(len({r["main"] for r in p["ranges"]} | {r["skip_mod"] for r in p["ranges"] if r["skip"]}) <= 1 for p in profiles)
    if flat:
        _note(ax, "Flat profiles: each profile uses one modulation order on every listed subcarrier", y=0.9)
    cax0 = fig.add_subplot(gs[0, 1])
    cax0.axis("off")

    # 2) heatmap profile x frequency --------------------------------------------
    ax2 = fig.add_subplot(gs[1, 0], sharex=ax)
    _style(ax2)
    ax2.grid(False)
    ax2.set_facecolor("#e9e5ee")
    vmin = float(np.nanmin(matrix)) if np.isfinite(matrix).any() else 0
    vmax = float(np.nanmax(matrix)) if np.isfinite(matrix).any() else 12
    step = (x[-1] - x[0]) / max(1, x.size - 1)
    im = ax2.imshow(np.ma.masked_invalid(matrix), aspect="auto", cmap=BRAND_CMAP, interpolation="nearest",
                    extent=(x[0] - step / 2, x[-1] + step / 2, len(profiles) - 0.5, -0.5),
                    vmin=max(0, vmin - 0.5), vmax=vmax + 0.5)
    ax2.set_yticks(range(len(profiles)))
    ax2.set_yticklabels([f"profile {p['profile_id']}" + (" ★" if p["profile_id"] == current else "")
                         + (" ·cm" if p["profile_id"] in modem_profiles else "") for p in profiles], fontsize=8)
    unlisted = max((p["stats"].get("unlisted_subcarriers", 0) for p in profiles), default=0)
    ax2.set_title("Modulation per profile and subcarrier" + (f" (grey = {unlisted} subcarriers not loaded: pilots/exclusions)" if unlisted else ""),
                  loc="left", fontsize=11, color=INK, fontweight="bold")
    cax = fig.add_subplot(gs[1, 1])
    cb = fig.colorbar(im, cax=cax)
    ticks = sorted({int(v) for v in np.unique(finite)}) if finite.size else []
    if ticks:
        cb.set_ticks(ticks)
    cb.ax.tick_params(labelsize=7)
    cb.set_label("bits", fontsize=7)

    # 3) modulation share per profile -------------------------------------------
    ax3 = fig.add_subplot(gs[2, 0])
    _style(ax3)
    ax3.grid(False)
    mods = sorted({m["modulation"] for p in profiles for m in p["stats"]["mix"]},
                  key=lambda name: next((r["main_bits"] for p in profiles for r in p["ranges"] if r["main"] == name and r["main_bits"] is not None), 0))
    colours = {m: BRAND_CMAP(i / max(1, len(mods) - 1)) for i, m in enumerate(mods)}
    left = np.zeros(len(profiles))
    for m in mods:
        share = np.array([next((e["pct"] for e in p["stats"]["mix"] if e["modulation"] == m), 0.0) for p in profiles])
        bars = ax3.barh(range(len(profiles)), share, left=left, color=colours[m], label=m, edgecolor="white", linewidth=0.6)
        for rect, value in zip(bars, share):
            if value >= 8:
                ax3.text(rect.get_x() + rect.get_width() / 2, rect.get_y() + rect.get_height() / 2, f"{value:.0f}%",
                         ha="center", va="center", fontsize=8, color="white", fontweight="bold")
        left += share
    ax3.set_yticks(range(len(profiles)))
    ax3.set_yticklabels([f"profile {p['profile_id']}" for p in profiles], fontsize=8)
    ax3.invert_yaxis()
    ax3.set_xlim(0, 100)
    ax3.set_xlabel("Share of listed subcarriers (%)", fontsize=8, color=INK)
    ax3.set_title("Modulation mix per profile", loc="left", fontsize=11, color=INK, fontweight="bold")
    ax3.legend(fontsize=7.5, frameon=False, ncol=min(8, len(mods)), loc="lower right", bbox_to_anchor=(1.0, 1.0))
    fig.add_subplot(gs[2, 1]).axis("off")

    # 4) capacity per profile -----------------------------------------------------
    inner = gs[3, 0].subgridspec(1, 2, wspace=0.28)
    ax4a = fig.add_subplot(inner[0, 0])
    ax4b = fig.add_subplot(inner[0, 1])
    for axis in (ax4a, ax4b):
        _style(axis)
    ids = [f"{p['profile_id']}" for p in profiles]
    colour_list = [LINE_COLOURS[k % len(LINE_COLOURS)] for k in range(len(profiles))]
    bps = [p["stats"]["bits_per_symbol"] for p in profiles]
    ax4a.bar(ids, bps, color=colour_list)
    for i, v in enumerate(bps):
        ax4a.text(i, v, f"{v:,}", ha="center", va="bottom", fontsize=7.5, color=INK)
    ax4a.set_title("Bits per OFDM symbol", loc="left", fontsize=11, color=INK, fontweight="bold")
    ax4a.set_xlabel("Profile", fontsize=8, color=INK)
    speeds = [(p.get("full_channel_speed_bps") or 0) / 1e9 for p in profiles]
    ax4b.bar(ids, speeds, color=colour_list)
    for i, (p, v) in enumerate(zip(profiles, speeds)):
        if v:
            cms = p.get("assigned_cms")
            ax4b.text(i, v, f"{v:.2f}" + (f"\n{cms} CM" if cms is not None else ""), ha="center", va="bottom", fontsize=7.5, color=INK)
    ax4a.set_ylim(0, max(bps + [1]) * 1.18)
    ax4b.set_ylim(0, max(speeds + [0.1]) * 1.25)
    ax4b.set_title("Full channel speed (Gbps, per CMTS)", loc="left", fontsize=11, color=INK, fontweight="bold")
    ax4b.set_xlabel("Profile", fontsize=8, color=INK)
    if not any(speeds):
        _note(ax4b, "The CMTS does not report a full channel speed")
    fig.add_subplot(gs[3, 1]).axis("off")

    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", facecolor="white")
    return base64.b64encode(buffer.getvalue()).decode("ascii")
