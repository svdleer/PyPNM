from pypnm.api.routes.cm.channel_stats.parser import _MODULATION_CODE, parse_ofdm_stats_raw

BASE = '1.3.6.1.4.1.4491.2.1.28.1.21.1'


def _parse(entries):
    return parse_ofdm_stats_raw(
        cm_index=None, partial_reason_result=None, us_iuc_stats_result=None, ds_ofdm_speed_result=None,
        ds_subcarrier_result={'result': {'success': True, 'results': entries}}, cm_ds_ofdm_channels=[], ds_dsid_stats=[],
    )['ds_subcarrier']


def test_modulation_codes_follow_the_mib() -> None:
    assert _MODULATION_CODE[2] == 'zeroValued'
    assert _MODULATION_CODE[3] == 'qpsk'
    assert _MODULATION_CODE[7] == 'qam256'
    assert _MODULATION_CODE[9] == 'qam1024'
    assert _MODULATION_CODE[11] == 'qam4096'
    assert _MODULATION_CODE[13] == 'qam16384'


def test_three_part_index_is_parsed_per_profile_and_range() -> None:
    entries = [
        {'oid': f'{BASE}.2.140003459.0.748', 'value': 3347},
        {'oid': f'{BASE}.3.140003459.0.748', 'value': 7},
        {'oid': f'{BASE}.2.140003459.1.748', 'value': 1999},
        {'oid': f'{BASE}.3.140003459.1.748', 'value': 9},
        {'oid': f'{BASE}.2.140003459.1.2000', 'value': 3347},
        {'oid': f'{BASE}.3.140003459.1.2000', 'value': 11},
        {'oid': f'{BASE}.4.140003459.1.2000', 'value': 2},   # other columns are ignored
    ]
    channels = _parse(entries)
    assert len(channels) == 1 and channels[0]['ifindex'] == 140003459
    assert [(r['profile_id'], r['start'], r['end'], r['modulation']) for r in channels[0]['ranges']] == [
        (0, 748, 3347, 'qam256'), (1, 748, 1999, 'qam1024'), (1, 2000, 3347, 'qam4096'),
    ]


def test_rows_without_a_modulation_column_are_skipped() -> None:
    assert _parse([{'oid': f'{BASE}.2.5.0.1', 'value': 10}])[0]['ranges'] == []
