"""
Agent --stage: prepare a nameserver whose named.conf doesn't include the
agent's file yet. Files and include are written and checked, rndc is never
run, and the first normal run after the switch finds nothing to do.
"""
import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

AGENT_PATH = Path(__file__).resolve().parents[1] / 'agents' / 'bindmanager_agent.py'
ASSIGNED = [{'name': 'a.example', 'zone_type': 'forward', 'serial': 2026112000},
            {'name': 'b.example', 'zone_type': 'forward', 'serial': 2026112001}]


def _load_agent():
    spec = importlib.util.spec_from_file_location('bindmanager_agent_stage', AGENT_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod      # dataclasses look the module up here
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def agent():
    return _load_agent()


@pytest.fixture
def cfg(agent, tmp_path):
    return agent.Config(api_url='http://x', api_key='k', zones_dir=tmp_path / 'zones',
                        named_conf_include=tmp_path / 'named.bindmanager.conf', rndc_bin='rndc',
                        checkzone_bin='true', checkconf_bin='true', lock_file=tmp_path / 'lock',
                        manifest_file=tmp_path / 'manifest.json', timeout=5)


def _content(cfg, name):
    serial = next(z['serial'] for z in ASSIGNED if z['name'] == name)
    return {'name': name, 'serial': serial, 'content': f'@ IN SOA x. y. ( {serial} ; Serial\n'}


def _no_rndc(*args, **kwargs):
    raise AssertionError('rndc must not run')


def test_stage_writes_files_and_include_without_rndc(agent, cfg):
    with patch.object(agent, 'fetch_assigned_zones', return_value=ASSIGNED), \
         patch.object(agent, 'fetch_zone_content', side_effect=_content), \
         patch.object(agent, 'reload_all', side_effect=_no_rndc), \
         patch.object(agent, 'reload_zone', side_effect=_no_rndc), \
         patch.object(agent, 'loaded_serial', side_effect=_no_rndc), \
         patch.object(agent, 'report_serving', side_effect=_no_rndc):
        assert agent.sync(cfg, stage=True) == 0

    assert sorted(p.name for p in cfg.zones_dir.iterdir()) == ['a.example.zone', 'b.example.zone']
    include = cfg.named_conf_include.read_text()
    assert f'zone "a.example" {{ type master; file "{cfg.zones_dir}/a.example.zone"; }};' in include
    assert 'zone "b.example"' in include
    assert agent.load_manifest(cfg) == {'a.example': 2026112000, 'b.example': 2026112001}


def test_first_normal_run_after_staging_changes_nothing(agent, cfg):
    with patch.object(agent, 'fetch_assigned_zones', return_value=ASSIGNED), \
         patch.object(agent, 'fetch_zone_content', side_effect=_content):
        agent.sync(cfg, stage=True)
    before = {p.name: p.read_text() for p in cfg.zones_dir.iterdir()}

    # named.conf now includes the file and named was reloaded by hand
    with patch.object(agent, 'fetch_assigned_zones', return_value=ASSIGNED), \
         patch.object(agent, 'fetch_zone_content', side_effect=AssertionError('nothing to fetch')), \
         patch.object(agent, 'reload_all', side_effect=_no_rndc), \
         patch.object(agent, 'reload_zone', side_effect=_no_rndc), \
         patch.object(agent, 'report_serving') as report:
        assert agent.sync(cfg) == 0

    assert {p.name: p.read_text() for p in cfg.zones_dir.iterdir()} == before
    assert report.called                        # normal runs report what named serves


def test_stage_fails_on_a_bad_zone_but_writes_the_rest(agent, cfg):
    def content(cfg, name):
        if name == 'b.example':
            raise agent.ApiError('HTTP 500')
        return _content(cfg, name)

    with patch.object(agent, 'fetch_assigned_zones', return_value=ASSIGNED), \
         patch.object(agent, 'fetch_zone_content', side_effect=content):
        assert agent.sync(cfg, stage=True) == 1

    assert [p.name for p in cfg.zones_dir.iterdir()] == ['a.example.zone']
    assert agent.load_manifest(cfg) == {'a.example': 2026112000}
    assert 'b.example' not in cfg.named_conf_include.read_text()


def test_without_stage_a_server_not_yet_switched_loses_its_new_files(agent, cfg):
    """Why --stage exists: before named.conf includes the agent's file,
    named never serves the new serials, so a normal first run takes every
    new file back out again."""
    with patch.object(agent, 'fetch_assigned_zones', return_value=ASSIGNED), \
         patch.object(agent, 'fetch_zone_content', side_effect=_content), \
         patch.object(agent, 'reload_all'), \
         patch.object(agent, 'loaded_serial', return_value=None), \
         patch.object(agent, 'LOAD_WAIT_SECONDS', 0), \
         patch.object(agent, 'report_serving'):
        assert agent.sync(cfg) == 1

    assert list(cfg.zones_dir.iterdir()) == []
    assert agent.load_manifest(cfg) == {}
