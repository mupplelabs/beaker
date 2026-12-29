"""Tests for Bambu Lab FTPS `.gcode.3mf` & G-code consumption tracking for non-RFID spools."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.models import Item, ItemStock, StockTransaction, StorageLocation, TransactionReason
from app.services import AuthService, SettingsService
from app.services.integrations import BambuService
from app.services.integrations._bambu_ftps import (
    BambuFtpsError,
    _download_3mf_sync,
    parse_sliced_3mf,
)
from app.services.integrations.ams_sync_service import AmsSyncService


@pytest.fixture(autouse=True)
def _reset_bambu_overrides():
    BambuService.set_test_overrides(mqtt_poller=None, ftps_fetcher=None)
    AmsSyncService.reset_debounce_cache()
    yield
    BambuService.set_test_overrides(mqtt_poller=None, ftps_fetcher=None)
    AmsSyncService.reset_debounce_cache()


def _build_test_3mf_bytes(
    *,
    slice_info_xml: str,
    plate_gcode: str,
    plate_num: int = 1,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/slice_info.config", slice_info_xml)
        zf.writestr(f"Metadata/plate_{plate_num}.gcode", plate_gcode)
    return buf.getvalue()


async def _setup_db(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "beaker_ftps_test.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("BAMBU_ENABLED", "true")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00A999999")
    monkeypatch.setenv("BAMBU_HOST", "192.168.1.50")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "12345678")
    get_settings.cache_clear()
    await dispose_engine()
    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_defaults(session)
    return factory


async def _create_filament_spool(
    session,
    *,
    code: str,
    name: str,
    material: str,
    color_hex: str,
    net_g: float = 1000.0,
    rfid_uid: str = "",
) -> Item:
    attrs = {
        "material": material,
        "color_hex": color_hex,
        "spool_tare_g": 200.0,
        "gross_weight_g": net_g + 200.0,
    }
    if rfid_uid:
        attrs["rfid_uid"] = rfid_uid
    loc = (
        await session.execute(
            select(StorageLocation).where(StorageLocation.code == "shelf-test")
        )
    ).scalar_one_or_none()
    if loc is None:
        loc = StorageLocation(name="Test Shelf", code="shelf-test")
        session.add(loc)
        await session.flush()
    item = Item(
        plugin_type="filament",
        code=code,
        name=name,
        unit="g",
        min_quantity=100.0,
        attributes=attrs,
    )
    session.add(item)
    await session.flush()
    session.add(ItemStock(item_id=item.id, storage_location_id=loc.id, quantity=net_g))
    await session.commit()
    await session.refresh(item)
    return item


def test_parse_sliced_3mf_extracts_filaments_and_layer_cumulative_grams():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <plate>
    <metadata key="index" value="1"/>
    <filament id="1" type="PLA" color="#112233" used_m="10.0" used_g="30.0" tray_info_idx="GFL99"/>
    <filament id="2" type="PETG" color="#AABBCC" used_m="5.0" used_g="15.0" tray_info_idx="GFG99"/>
  </plate>
</config>"""
    # 10.0 m = 10000 mm -> 30.0 g => 0.003 g/mm
    # 5.0 m = 5000 mm -> 15.0 g => 0.003 g/mm
    gcode = "\n".join(
        [
            "M83",
            "; layer num/total_layer_count: 1/3",
            "T0",
            "T1000",  # Bambu virtual tool command must not hijack filament_id
            "G1 X10 Y10 E2000",  # 6.0 g of filament 1
            "; layer num/total_layer_count: 2/3",
            "G1 X20 Y20 E3000",  # +9.0 g = 15.0 g of filament 1
            "T1",
            "G1 X30 Y30 E2500",  # 7.5 g of filament 2
            "; layer num/total_layer_count: 3/3",
            "G1 X40 Y40 E2500",  # +7.5 g = 15.0 g of filament 2
        ]
    )
    raw = _build_test_3mf_bytes(slice_info_xml=xml, plate_gcode=gcode, plate_num=1)
    parsed = parse_sliced_3mf(raw, job_id="job-42", file_path="/cache/test.gcode.3mf")

    assert len(parsed.filaments) == 2
    assert parsed.filaments[0].material == "PLA"
    assert parsed.filaments[0].color_hex == "#112233"
    assert parsed.filaments[0].used_g == 30.0
    assert parsed.filaments[1].material == "PETG"
    assert parsed.filaments[1].used_g == 15.0

    assert parsed.grams_at_layer(1, 1) == pytest.approx(6.0, abs=0.05)
    assert parsed.grams_at_layer(1, 2) == pytest.approx(15.0, abs=0.05)
    assert parsed.grams_at_layer(2, 2) == pytest.approx(7.5, abs=0.05)
    assert parsed.grams_at_layer(2, 3) == pytest.approx(15.0, abs=0.05)


@pytest.mark.asyncio
async def test_non_rfid_spool_ftps_running_cache_and_finish_deduction(tmp_path: Path, monkeypatch):
    factory = await _setup_db(tmp_path, monkeypatch)
    async with factory() as session:
        spool = await _create_filament_spool(
            session,
            code="FIL-3P-01",
            name="Polymaker PLA Charcoal",
            material="PLA",
            color_hex="#222222",
            net_g=1000.0,
        )
        spool_id = spool.id

    xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <plate>
    <metadata key="index" value="1"/>
    <filament id="1" type="PLA" color="#222222" used_m="14.5" used_g="43.5"/>
  </plate>
</config>"""
    gcode = "M83\n; layer num/total_layer_count: 1/1\nT0\nG1 X10 Y10 E14500\n"
    parsed_job = parse_sliced_3mf(
        _build_test_3mf_bytes(slice_info_xml=xml, plate_gcode=gcode),
        job_id="job-non-rfid-1",
        file_path="/cache/Bracket.gcode.3mf",
    )

    fetch_calls = 0

    async def _fake_ftps_fetch(**_kwargs):
        nonlocal fetch_calls
        fetch_calls += 1
        return parsed_job

    BambuService.set_test_overrides(ftps_fetcher=_fake_ftps_fetch)

    def _make_mqtt_payload(state: str) -> dict:
        return {
            "print": {
                "gcode_state": state,
                "subtask_id": "job-non-rfid-1",
                "subtask_name": "Bracket",
                "gcode_file": "/data/Metadata/plate_1.gcode",
                "ams_mapping": [2],  # slicer filament 1 -> physical AMS Slot 3 (0-based 2)
                "ams": {
                    "tray_now": "2",
                    "ams": [
                        {
                            "id": "0",
                            "tray": [
                                {
                                    "id": "2",
                                    "tray_type": "PLA",
                                    "tray_color": "222222FF",
                                    "remain": -1,
                                    "tag_uid": "0000000000000000",
                                }
                            ],
                        }
                    ],
                },
            }
        }

    # 1) RUNNING: fetches .gcode.3mf once, caches it, does not deduct yet
    async with factory() as session:
        snap_run = await BambuService.process_event(session, _make_mqtt_payload("RUNNING"))
        assert fetch_calls == 1
        assert snap_run.deductions == []

    # 2) FINISH: uses cached SlicedJobData (no 2nd FTPS call), deducts 43.5g from Slot 3 spool
    async with factory() as session:
        snap_fin = await BambuService.process_event(session, _make_mqtt_payload("FINISH"))
        assert fetch_calls == 1
        assert len(snap_fin.deductions) == 1
        assert snap_fin.deductions[0]["consumed_g"] == 43.5
        assert snap_fin.deductions[0]["remaining_net_g"] == 956.5

    # 3) Duplicate FINISH poll: no double deduction
    async with factory() as session:
        snap_dup = await BambuService.process_event(session, _make_mqtt_payload("FINISH"))
        assert fetch_calls == 1
        assert snap_dup.deductions == []

    async with factory() as session:
        stock = (
            await session.execute(select(ItemStock).where(ItemStock.item_id == spool_id))
        ).scalar_one()
        assert stock.quantity == 956.5
        txs = (
            await session.execute(
                select(StockTransaction).where(
                    StockTransaction.item_id == spool_id,
                    StockTransaction.reason == TransactionReason.USAGE,
                )
            )
        ).scalars().all()
        assert len(txs) == 1
        assert txs[0].delta == -43.5


@pytest.mark.asyncio
async def test_failed_print_deducts_exact_layer_cumulative_grams(tmp_path: Path, monkeypatch):
    factory = await _setup_db(tmp_path, monkeypatch)
    async with factory() as session:
        spool = await _create_filament_spool(
            session,
            code="FIL-3P-02",
            name="eSUN PETG Orange",
            material="PETG",
            color_hex="#FF6600",
            net_g=800.0,
        )
        spool_id = spool.id

    xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <plate>
    <metadata key="index" value="1"/>
    <filament id="1" type="PETG" color="#FF6600" used_m="20.0" used_g="60.0"/>
  </plate>
</config>"""
    # 0.003 g/mm -> Layer 1: 12g, Layer 2: +18g = 30g, Layer 3: +30g = 60g
    gcode = "\n".join(
        [
            "M83",
            "; layer num/total_layer_count: 1/3",
            "T0",
            "G1 X10 Y10 E4000",
            "; layer num/total_layer_count: 2/3",
            "G1 X20 Y20 E6000",
            "; layer num/total_layer_count: 3/3",
            "G1 X30 Y30 E10000",
        ]
    )
    parsed_job = parse_sliced_3mf(
        _build_test_3mf_bytes(slice_info_xml=xml, plate_gcode=gcode),
        job_id="job-failed-1",
    )

    async def _fake_ftps_fetch(**_kwargs):
        return parsed_job

    BambuService.set_test_overrides(ftps_fetcher=_fake_ftps_fetch)

    def _payload(state: str, layer_num: int, mc_percent: int) -> dict:
        return {
            "print": {
                "gcode_state": state,
                "subtask_id": "job-failed-1",
                "subtask_name": "Box",
                "layer_num": layer_num,
                "mc_percent": mc_percent,
                "ams_mapping": [0],
                "ams": {
                    "tray_now": "0",
                    "ams": [
                        {
                            "id": "0",
                            "tray": [
                                {
                                    "id": "0",
                                    "tray_type": "PETG",
                                    "tray_color": "FF6600FF",
                                    "remain": -1,
                                }
                            ],
                        }
                    ],
                },
            }
        }

    async with factory() as session:
        await BambuService.process_event(session, _payload("RUNNING", 1, 10))

    async with factory() as session:
        # Print fails at layer 2 (mc_percent=70 would be 42g, but exact layer 2 is 30.0g)
        snap_fail = await BambuService.process_event(session, _payload("FAILED", 2, 70))
        assert len(snap_fail.deductions) == 1
        assert snap_fail.deductions[0]["consumed_g"] == 30.0
        assert snap_fail.deductions[0]["remaining_net_g"] == 770.0

    async with factory() as session:
        stock = (
            await session.execute(select(ItemStock).where(ItemStock.item_id == spool_id))
        ).scalar_one()
        assert stock.quantity == 770.0


def test_download_3mf_sync_strict_matching_and_unsaved_fallback(monkeypatch):
    import ftplib as _ftplib
    from app.services.integrations import _bambu_ftps

    fake_files = {
        "/Körper1.gcode.3mf": b"OLD_WRONG_FILE",
        "/(Nicht_gespeichert).gcode.3mf": b"UNSAVED_PROJECT_BYTES",
    }

    class _FakeFTP:
        def __init__(self, **_kwargs):
            pass

        def connect(self, **_kwargs):
            return "220 OK"

        def login(self, **_kwargs):
            return "230 OK"

        def prot_p(self):
            return "200 OK"

        def nlst(self, directory):
            if directory == "/":
                return list(fake_files.keys())
            return []

        def retrbinary(self, cmd, callback):
            path = cmd.split(" ", 1)[1]
            if path not in fake_files:
                raise _ftplib.error_perm("550 Not found")
            callback(fake_files[path])

        def quit(self):
            pass

    monkeypatch.setattr(_bambu_ftps, "ImplicitFTP_TLS", _FakeFTP)

    # 1) Unmatched subtask_name picks explicit /(Nicht_gespeichert).gcode.3mf
    path, raw = _download_3mf_sync(
        host="192.168.1.50",
        port=990,
        access_code="12345678",
        gcode_file="/data/Metadata/plate_2.gcode",
        subtask_name="SpoolBox_Boden",
        timeout=5.0,
    )
    assert path == "/(Nicht_gespeichert).gcode.3mf"
    assert raw == b"UNSAVED_PROJECT_BYTES"

    # 2) Without (Nicht_gespeichert)/(unsaved) and without name match -> skips with BambuFtpsError
    fake_files.pop("/(Nicht_gespeichert).gcode.3mf")
    with pytest.raises(BambuFtpsError, match="No matching .gcode.3mf"):
        _download_3mf_sync(
            host="192.168.1.50",
            port=990,
            access_code="12345678",
            gcode_file="/data/Metadata/plate_2.gcode",
            subtask_name="SpoolBox_Boden",
            timeout=5.0,
        )


@pytest.mark.asyncio
async def test_ftps_rfid_opt_in_controls_rfid_slot_deduction(tmp_path: Path, monkeypatch):
    factory = await _setup_db(tmp_path, monkeypatch)
    async with factory() as session:
        rfid_spool = await _create_filament_spool(
            session,
            code="FIL-RFID-01",
            name="Bambu PLA Basic Jade White",
            material="PLA",
            color_hex="#FFFFFF",
            net_g=700.0,
            rfid_uid="8ED5B89900000100",
        )
        rfid_id = rfid_spool.id

    xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <plate>
    <metadata key="index" value="1"/>
    <filament id="1" type="PLA" color="#FFFFFF" used_m="4.0" used_g="12.0"/>
  </plate>
</config>"""
    gcode = "M83\n; layer num/total_layer_count: 1/1\nT0\nG1 X10 Y10 E4000\n"
    parsed_job = parse_sliced_3mf(
        _build_test_3mf_bytes(slice_info_xml=xml, plate_gcode=gcode),
        job_id="job-rfid-1",
    )

    async def _fake_ftps_fetch(**_kwargs):
        return parsed_job

    BambuService.set_test_overrides(ftps_fetcher=_fake_ftps_fetch)

    def _rfid_payload(state: str, job_id: str, remain_pct: int) -> dict:
        return {
            "print": {
                "gcode_state": state,
                "subtask_id": job_id,
                "subtask_name": "WhiteClip",
                "ams_mapping": [0],
                "ams": {
                    "tray_now": "0",
                    "ams": [
                        {
                            "id": "0",
                            "tray": [
                                {
                                    "id": "0",
                                    "tray_type": "PLA",
                                    "tray_color": "FFFFFFFF",
                                    "remain": remain_pct,
                                    "tag_uid": "8ED5B89900000100",
                                    "tray_weight": "1000",
                                }
                            ],
                        }
                    ],
                },
            }
        }

    # Default (ftps_include_rfid_spools=False): FTPS skips RFID slot, remain=70 keeps 700.0g
    async with factory() as session:
        await BambuService.process_event(session, _rfid_payload("RUNNING", "job-rfid-1", 70))
        snap = await BambuService.process_event(session, _rfid_payload("FINISH", "job-rfid-1", 70))
        assert snap.deductions == []

    # Enable opt-in (ftps_include_rfid_spools=True): FTPS deducts 12.0g, and remain=68 on next poll does NOT double-deduct
    async with factory() as session:
        await SettingsService.update_many(
            session, {"bambu.ftps_include_rfid_spools": True}, user_id=1
        )
        parsed_job.job_id = "job-rfid-2"
        await BambuService.process_event(session, _rfid_payload("RUNNING", "job-rfid-2", 70))
        snap2 = await BambuService.process_event(session, _rfid_payload("FINISH", "job-rfid-2", 70))
        assert len(snap2.deductions) == 1
        assert snap2.deductions[0]["consumed_g"] == 12.0
        assert snap2.deductions[0]["remaining_net_g"] == 688.0

        # Subsequent IDLE poll where printer RFID jumps to 68% (680g) must NOT deduct another 8g
        snap_idle = await BambuService.process_event(session, _rfid_payload("IDLE", "", 68))
        assert snap_idle.deductions == []

    async with factory() as session:
        stock = (
            await session.execute(select(ItemStock).where(ItemStock.item_id == rfid_id))
        ).scalar_one()
        assert stock.quantity == 688.0
