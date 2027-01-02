from __future__ import annotations

import csv
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError
from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


observed_grid = load_module(
    "build_temperature_distribution_tool_data",
    ROOT / "scripts" / "build_temperature_distribution_tool_data.py",
)
forecast = load_module(
    "update_temperature_distribution_forecast",
    ROOT / "scripts" / "update_temperature_distribution_forecast.py",
)
suikei = load_module(
    "update_suikei_realtime_tiles",
    ROOT / "scripts" / "update_suikei_realtime_tiles.py",
)
public_update = load_module(
    "update_weather_distribution_public",
    ROOT / "scripts" / "update_weather_distribution_public.py",
)
contract = load_module(
    "verify_weather_distribution_contract",
    ROOT / "scripts" / "verify_weather_distribution_contract.py",
)
station_records = load_module(
    "update_temperature_station_records",
    ROOT / "scripts" / "update_temperature_station_records.py",
)


def write_daily_reference(
    data_dir: Path,
    target_date: str,
    element: str = "max",
    station_count: int = 800,
) -> None:
    payload = {
        "target_date": target_date,
        "element": element,
        "source": "daily",
        "station_count": station_count,
        "stations": [{"station_key": f"station-{index}"} for index in range(station_count)],
    }
    path = data_dir / f"observed_{target_date.replace('-', '')}_{element}_station_values.json"
    path.write_text(json.dumps(payload), encoding="utf-8")


class ForecastRolloverTests(unittest.TestCase):
    def test_local_startup_waits_for_two_days_before_building_same_year_grids(self):
        with tempfile.TemporaryDirectory() as temporary:
            index = Path(temporary) / "index.json"
            args = SimpleNamespace(index=index, station_dir=index.parent, out_dir=index.parent, forecast_date="2027-01-01")
            for latest in (None, "2027-01-01"):
                with self.subTest(latest=latest), mock.patch.object(observed_grid, "load_station_values") as load:
                    index.write_text(json.dumps({"current_year": {"year": 2027, "latest_date": latest}}))
                    observed_grid.build(args)
                    load.assert_not_called()
            index.write_text(json.dumps({"current_year": {"year": 2027, "latest_date": "2027-01-02"}}))
            with mock.patch.object(observed_grid, "load_station_values") as load, mock.patch.object(
                observed_grid, "find_grid_csv", side_effect=FileNotFoundError
            ), self.assertRaises(FileNotFoundError):
                observed_grid.build(args)
            self.assertEqual([call.args[-1] for call in load.call_args_list], [date(2027, 1, 2), date(2027, 1, 1)])

    def test_new_year_forecast_uses_dated_december_observations(self):
        with tempfile.TemporaryDirectory() as temporary:
            data_dir = Path(temporary)
            index = data_dir / "index.json"
            args = SimpleNamespace(index=index, out_dir=data_dir, station_dir=data_dir)
            reference = data_dir / "observed_20261231_max_station_values.json"
            station = {"longitude": 139.75, "latitude": 35.7, "value_c": 7.8}
            normal = forecast.StationNormal("test", "Tokyo", "Tokyo", 139.75, 35.7, 10.5)
            cases = (
                (None, "daily", 800, "observed_daily"),
                (None, "realtime", 800, "observed_realtime"),
                ("2027-01-01", "realtime", 800, "observed_realtime"),
                ("2027-01-01", "daily", 799, "observed_realtime"),
            )
            for latest, source, count, expected in cases:
                with self.subTest(latest=latest, source=source, count=count):
                    index.write_text(json.dumps({"current_year": {"year": 2027, "latest_date": latest}}))
                    reference.write_text(json.dumps({
                        "source": source, "target_date": "2026-12-31", "element": "max",
                        "station_count": count, "stations": [station] * count,
                    }))
                    slot = {"id": "today_max", "element": "max"}
                    with mock.patch.object(forecast, "load_station_normals", return_value=[normal]):
                        forecast.write_forecast_points(slot, [(139.75, 35.7, 15.0)], "20270101090000", args)
                    self.assertEqual(slot["previous_comparison_source"], expected)
                    self.assertEqual(slot["previous_comparison_date"], "2026-12-31")
                    path = data_dir / "forecast_today_max_anomaly_normal.csv"
                    with path.open(encoding="utf-8-sig") as handle:
                        row = next(csv.DictReader(handle))
                    self.assertEqual(row["target_date"], "2027-01-01")
                    self.assertEqual(float(row["previous_diff_c"]), 7.2)
                    self.assertEqual(float(row["anomaly_c"]), 4.5)

    def test_current_year_only_covers_observed_days_in_that_year(self):
        index = {"current_year": {"year": 2027, "latest_date": "2027-01-01"}}
        self.assertFalse(forecast.current_year_covers(index, date(2026, 12, 31)))
        self.assertTrue(forecast.current_year_covers(index, date(2027, 1, 1)))
        self.assertFalse(forecast.current_year_covers(index, date(2027, 1, 2)))

    def test_daily_reference_beats_lagging_climatology_index_date(self):
        with tempfile.TemporaryDirectory() as temporary:
            data_dir = Path(temporary)
            target_date = date.fromisoformat("2026-07-31")
            self.assertFalse(
                forecast.observed_daily_station_reference_ready(data_dir, target_date, "max")
            )
            write_daily_reference(data_dir, target_date.isoformat())
            self.assertTrue(
                forecast.observed_daily_station_reference_ready(data_dir, target_date, "max")
            )

    def test_record_months_cover_month_and_year_seams(self):
        self.assertEqual(
            public_update.record_months_for_refresh(
                datetime.fromisoformat("2026-07-31T05:00:00+09:00")
            ),
            [7, 8],
        )
        self.assertEqual(
            public_update.record_months_for_refresh(
                datetime.fromisoformat("2026-12-31T05:00:00+09:00")
            ),
            [1, 12],
        )

    def test_contract_record_months_ignore_three_hour_month_seam(self):
        manifest = {
            "layers": {
                "daily": {
                    "slots": [
                        {
                            "status": "available",
                            "target_date": "2026-07-30",
                        },
                        {
                            "status": "available",
                            "target_date": "2026-07-31",
                        },
                    ]
                },
                "temp3h": {
                    "slots": [
                        {
                            "status": "available",
                            "target_date": "2026-08-01",
                        }
                    ]
                },
            }
        }
        self.assertEqual(contract.forecast_daily_record_months(manifest), {7})

    def test_contract_record_months_include_daily_month_seam(self):
        manifest = {
            "layers": {
                "daily": {
                    "slots": [
                        {
                            "status": "available",
                            "target_date": "2026-07-31",
                        },
                        {
                            "status": "available",
                            "target_date": "2026-08-01",
                        },
                    ]
                }
            }
        }
        self.assertEqual(contract.forecast_daily_record_months(manifest), {7, 8})

    def test_forecast_source_states_detect_one_layer_advancing(self):
        manifest = {
            "layers": {
                "daily": {
                    "slots": [
                        {"element": "min", "basetime": "20260729080000"},
                        {"element": "max", "basetime": "20260729200000"},
                    ]
                },
                "temp3h": {"slots": [{"basetime": "20260729200000"}]},
                "weather3h": {"slots": [{"basetime": "20260729200000"}]},
                "precip3h": {"slots": [{"basetime": "20260729200000"}]},
                "snow3h": {"slots": [{"basetime": "20260729200000"}]},
            }
        }
        target_times = [
            {
                "basetime": "20260729200000",
                "elements": [
                    "min_temp_point",
                    "max_temp_point",
                    "temp_point",
                    "wm",
                    "r3",
                    "s3",
                ],
            }
        ]
        states = public_update.forecast_source_states(manifest, target_times)
        self.assertEqual(
            states["daily_min"],
            ("20260729080000", "20260729200000"),
        )
        self.assertTrue(
            all(local == remote for name, (local, remote) in states.items() if name != "daily_min")
        )

    def test_statistics_period_parser_keeps_one_digit_month_boundaries(self):
        self.assertEqual(
            station_records.parse_statistics_period("1978/72026/7"),
            ("1978-07", "2026-07"),
        )
        self.assertEqual(
            station_records.parse_statistics_period("1942/9 2026/7"),
            ("1942-09", "2026-07"),
        )

    def test_tomorrow_slot_checks_previous_cycle_even_if_today_is_unavailable(self):
        self.assertTrue(
            forecast.should_use_previous_forecast(
                "tomorrow_min",
                {"id": "today_min", "status": "unavailable"},
            )
        )

    def test_previous_cycle_tomorrow_file_is_valid_fallback(self):
        points = [(130.0, 35.0, 20.0), (131.0, 36.0, 21.0)]
        with tempfile.TemporaryDirectory() as temporary:
            out_dir = Path(temporary)
            path = out_dir / "forecast_tomorrow_min_anomaly_30y.csv"
            with path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(
                    handle,
                    fieldnames=["longitude", "latitude", "forecast_c", "target_date"],
                )
                writer.writeheader()
                writer.writerows(
                    [
                        {
                            "longitude": "130.00000",
                            "latitude": "35.00000",
                            "forecast_c": "19.0",
                            "target_date": "2026-07-28",
                        },
                        {
                            "longitude": "131.00000",
                            "latitude": "36.00000",
                            "forecast_c": "20.0",
                            "target_date": "2026-07-28",
                        },
                    ]
                )
            values, reason = forecast.load_previous_forecast_grid(
                out_dir,
                ["today_min", "tomorrow_min"],
                date(2026, 7, 28),
                points,
            )
        self.assertEqual(reason, "matched:tomorrow_min")
        self.assertEqual(values.tolist(), [19.0, 20.0])

    def test_tomorrow_max_uses_forecast_only_while_today_max_is_available(self):
        self.assertTrue(
            forecast.should_use_previous_forecast(
                "tomorrow_max",
                {"id": "today_max", "status": "available"},
            )
        )
        self.assertFalse(
            forecast.should_use_previous_forecast(
                "tomorrow_max",
                {"id": "today_max", "status": "unavailable"},
            )
        )
        self.assertFalse(forecast.should_use_previous_forecast("tomorrow_max", None))

    def test_public_contract_rejects_forecast_comparison_after_max_cutoff(self):
        manifest = {
            "layers": {
                "daily": {
                    "slots": [
                        {"id": "today_max", "status": "unavailable", "target_date": "2026-07-29"},
                        {
                            "id": "tomorrow_max",
                            "status": "available",
                            "target_date": "2026-07-30",
                            "previous_comparison_source": "forecast",
                            "previous_comparison_date": "2026-07-29",
                        },
                    ]
                }
            }
        }
        errors: list[str] = []
        contract.validate_forecast_previous_comparison_sources(manifest, errors)
        self.assertEqual(
            errors,
            ["tomorrow_max comparison source must be observed after today_max cutoff: forecast"],
        )

    def test_public_contract_accepts_observed_comparison_after_max_cutoff(self):
        manifest = {
            "layers": {
                "daily": {
                    "slots": [
                        {"id": "today_max", "status": "unavailable", "target_date": "2026-07-29"},
                        {
                            "id": "tomorrow_max",
                            "status": "available",
                            "target_date": "2026-07-30",
                            "previous_comparison_source": "observed_realtime",
                            "previous_comparison_date": "2026-07-29",
                        },
                    ]
                }
            }
        }
        errors: list[str] = []
        with tempfile.TemporaryDirectory() as temporary:
            contract.validate_forecast_previous_comparison_sources(
                manifest,
                errors,
                Path(temporary),
            )
            self.assertEqual(errors, [])

    def test_public_contract_rejects_realtime_when_daily_reference_is_ready(self):
        manifest = {
            "layers": {
                "daily": {
                    "slots": [
                        {
                            "id": "today_max",
                            "element": "max",
                            "status": "available",
                            "target_date": "2026-08-01",
                            "previous_comparison_source": "observed_realtime",
                            "previous_comparison_date": "2026-07-31",
                        }
                    ]
                }
            }
        }
        errors: list[str] = []
        with tempfile.TemporaryDirectory() as temporary:
            data_dir = Path(temporary)
            write_daily_reference(data_dir, "2026-07-31")
            contract.validate_forecast_previous_comparison_sources(manifest, errors, data_dir)
        self.assertEqual(
            errors,
            [
                "forecast today_max comparison source must promote to observed_daily "
                "when daily reference is ready: observed_realtime"
            ],
        )


class SuikeiRetentionTests(unittest.TestCase):
    def test_partial_upstream_window_retains_last_good_slot(self):
        remote = [f"20260728{hour:02d}0000" for hour in range(47)]
        existing = ["20260726080000", *remote[:4]]
        selected = suikei.select_retained_slot_ids(remote, existing, 48)
        self.assertEqual(len(selected), 48)
        self.assertIn("20260726080000", selected)
        self.assertEqual(len(selected), len(set(selected)))


class SuikeiMissingLayerTests(unittest.TestCase):
    def test_browser_manifest_preserves_missing_flag_and_hour_selection(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node is required for the browser manifest regression")
        app = ROOT / "app.js"
        if not app.is_file():
            app = ROOT / "public" / "temperature-distribution" / "app.js"
        source = app.read_text()
        start = source.index("function applySuikeiManifest(manifest)")
        end = source.index("\nfunction applyObservedManifest", start)
        script = '''
import vm from 'node:vm';
import assert from 'node:assert/strict';
const context = vm.createContext({state: {suikeiManifest: null, suikeiSlotIndex: 0, observedRealtimeLayers: {}}});
vm.runInContext(`function suikeiSlots() { return state.suikeiManifest?.slots || []; }
function currentSuikeiSlot() { return suikeiSlots()[state.suikeiSlotIndex]; }`, context);
vm.runInContext(SOURCE, context);
context.manifest = {availability: true, slots: [
 {validtime: '20261201160000', layers: {sunshine: {availability: false, status: 'missing'}}},
 {validtime: '20261201170000', layers: {sunshine: {availability: true, status: 'available'}}}
]};
vm.runInContext('applySuikeiManifest(manifest)', context);
assert.equal(context.manifest.slots[0].layers.sunshine.availability, false);
assert.equal(context.state.suikeiSlotIndex, 0);
assert.equal(context.state.observedRealtimeLayers.sunshine.available, true);
'''.replace("SOURCE", json.dumps(source[start:end]))
        subprocess.run([node, "--input-type=module", "--eval", script], check=True, capture_output=True)

    def png(self, visible):
        stream = io.BytesIO()
        Image.new("RGBA", (2, 2), (20, 40, 60, 255 if visible else 0)).save(stream, format="PNG")
        return stream.getvalue()

    def test_missing_history_does_not_block_next_slot(self):
        targets = [
            {"basetime": t, "validtime": t, "elements": list(suikei.ELEMENTS.values())}
            for t in ["20261201160000", "20261201170000"]
        ]
        def source(url):
            if url == suikei.TARGET_TIMES_URL:
                return json.dumps(targets).encode()
            missing = "/20261201160000/" in url and "/suns1h/" in url
            return self.png(not missing)
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as temp:
            out = Path(temp)
            args = mock.Mock(out_dir=out, zooms="8", workers=1, keep_slots=2, overview_only=False)
            with (
                mock.patch.object(suikei, "parse_args", return_value=args),
                mock.patch.object(suikei, "fetch", side_effect=source),
                mock.patch.object(suikei, "tile_coordinates", return_value=[(8, 113, 50)]),
                mock.patch.object(suikei, "update_temperature_labels", return_value={"validtime": targets[-1]["validtime"], "label_count": 0}),
                mock.patch("builtins.print"),
            ):
                suikei.main()
            manifest = json.loads((out / "suikei_realtime_manifest.json").read_text())
            self.assertEqual(manifest["validtime"], targets[-1]["validtime"])
            self.assertEqual(manifest["slot_count"], 2)
            missing = manifest["slots"][0]["layers"]["sunshine"]
            self.assertEqual(missing["status"], "missing")
            self.assertIs(missing["availability"], False)
            self.assertEqual(missing["visible_tile_count"], 0)
            self.assertEqual(manifest["slots"][0]["layers"]["temperature"]["status"], "available")
            self.assertEqual(manifest["slots"][1]["layers"]["sunshine"]["status"], "available")
            errors = []
            for slot in manifest["slots"]:
                contract.validate_suikei_slot(out, slot, errors)
                self.assertTrue(suikei.slot_is_intact(out, slot, [8]))
            self.assertEqual(errors, [])
            missing.pop("status")
            self.assertFalse(suikei.slot_is_intact(out, manifest["slots"][0], [8]))
            contract.validate_suikei_slot(out, manifest["slots"][0], errors)
            self.assertTrue(any("empty unmarked layer" in error for error in errors))

    def test_transport_and_corrupt_png_are_not_reported_as_source_missing(self):
        for failure in [HTTPError("https://example.invalid", 503, "unavailable", {}, None), b"broken PNG"]:
            with self.subTest(failure=type(failure).__name__), tempfile.TemporaryDirectory(dir=ROOT / "tests") as temp:
                with (
                    mock.patch.object(suikei, "tile_coordinates", return_value=[(8, 113, 50)]),
                    mock.patch.object(suikei, "fetch", side_effect=failure if isinstance(failure, Exception) else None, return_value=failure),
                ):
                    with self.assertRaisesRegex(RuntimeError, "JMA tile download failures"):
                        suikei.download_slot(Path(temp), {"basetime": "20261201160000", "validtime": "20261201160000"}, [8], 1)
                self.assertEqual(list(Path(temp).glob("suikei-*")), [])

    def test_missing_layer_is_retried_hourly_and_corrected_overview_is_rebuilt(self):
        now = datetime.now(timezone.utc)
        layer = suikei.layer_metadata("sunshine", "20261201160000", 1, 0)
        slot = {"layers": {"sunshine": layer}}
        layer["checked_at"] = now.isoformat()
        self.assertFalse(suikei.missing_retry_due(slot, now + timedelta(minutes=59)))
        self.assertTrue(suikei.missing_retry_due(slot, now + timedelta(hours=1)))
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as temp:
            out = Path(temp)
            old = out / "suikei_overviews" / "20261201160000"
            old.mkdir(parents=True)
            (old / "sunshine.png").write_bytes(self.png(False))
            with (
                mock.patch.object(suikei, "tile_coordinates", return_value=[(8, 113, 50)]),
                mock.patch.object(suikei, "fetch", return_value=self.png(True)),
            ):
                corrected = suikei.download_slot(out, {"basetime": "20261201160000", "validtime": "20261201160000"}, [8], 1)
                corrected = suikei.ensure_slot_overviews(out, corrected, 8)
            self.assertEqual(corrected["layers"]["sunshine"]["status"], "available")
            self.assertTrue(suikei.has_visible_pixels((old / "sunshine.png").read_bytes()))

    def test_missing_temperature_does_not_keep_labels_from_another_time(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as temp:
            out = Path(temp)
            with mock.patch.object(suikei, "fetch", side_effect=AssertionError("must not fetch labels")):
                payload = suikei.update_temperature_labels(out, {"basetime": "20261201160000", "validtime": "20261201160000"}, 1, available=False)
            self.assertIs(payload["availability"], False)
            self.assertEqual(payload["labels"], [])


class UpdateOrderTests(unittest.TestCase):
    def test_new_year_initializes_once_and_resumes_daily_updates_on_january_second(self):
        with tempfile.TemporaryDirectory() as temporary:
            index = Path(temporary) / "index.json"
            with mock.patch.object(public_update, "STATION_INDEX", index), mock.patch.object(
                public_update, "datetime"
            ) as clock:
                clock.now.return_value = datetime(2027, 1, 1, 5, tzinfo=public_update.JST)
                index.write_text(json.dumps({"current_year": {"year": 2026, "latest_date": "2026-12-31"}}))
                self.assertFalse(public_update.daily_observations_are_current())
                index.write_text(json.dumps({"current_year": {"year": 2027, "latest_date": None}}))
                self.assertTrue(public_update.daily_observations_are_current())
                clock.now.return_value += timedelta(days=1)
                self.assertFalse(public_update.daily_observations_are_current())
                index.write_text(json.dumps({"current_year": {"year": 2027, "latest_date": "2027-01-01"}}))
                self.assertTrue(public_update.daily_observations_are_current())

    def test_latest_time_probe_retries_transient_404(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"2026-08-08T19:20:00+09:00\n"
        with (
            mock.patch.object(
                public_update,
                "urlopen",
                side_effect=[
                    HTTPError(
                        public_update.AMEDAS_LATEST_TIME_URL,
                        404,
                        "Not Found",
                        {},
                        None,
                    ),
                    response,
                ],
            ),
            mock.patch.object(public_update.time, "sleep") as sleep,
        ):
            self.assertEqual(
                public_update.fetch_text(public_update.AMEDAS_LATEST_TIME_URL),
                "2026-08-08T19:20:00+09:00",
            )

        sleep.assert_called_once_with(1)

    def test_latest_time_probe_does_not_retry_non_transient_403(self):
        with (
            mock.patch.object(
                public_update,
                "urlopen",
                side_effect=HTTPError(
                    public_update.AMEDAS_LATEST_TIME_URL,
                    403,
                    "Forbidden",
                    {},
                    None,
                ),
            ),
            mock.patch.object(public_update.time, "sleep") as sleep,
        ):
            with self.assertRaises(HTTPError):
                public_update.fetch_text(public_update.AMEDAS_LATEST_TIME_URL)

        sleep.assert_not_called()

    def test_invalid_evening_max_comparison_forces_forecast_refresh(self):
        manifest = {
            "layers": {
                "daily": {
                    "slots": [
                        {"id": "today_max", "status": "unavailable", "target_date": "2026-07-29"},
                        {
                            "id": "tomorrow_max",
                            "status": "available",
                            "target_date": "2026-07-30",
                            "previous_comparison_source": "forecast",
                            "previous_comparison_date": "2026-07-29",
                        },
                    ]
                }
            }
        }
        with tempfile.TemporaryDirectory() as temporary:
            data_dir = Path(temporary)
            self.assertTrue(public_update.forecast_comparison_refresh_required(manifest, data_dir))
            manifest["layers"]["daily"]["slots"][1]["previous_comparison_source"] = "observed_realtime"
            self.assertFalse(public_update.forecast_comparison_refresh_required(manifest, data_dir))

    def test_daily_reference_forces_realtime_comparison_promotion(self):
        manifest = {
            "layers": {
                "daily": {
                    "slots": [
                        {
                            "id": "today_max",
                            "element": "max",
                            "status": "available",
                            "target_date": "2026-08-01",
                            "previous_comparison_source": "observed_realtime",
                            "previous_comparison_date": "2026-07-31",
                        }
                    ]
                }
            }
        }
        with tempfile.TemporaryDirectory() as temporary:
            data_dir = Path(temporary)
            self.assertFalse(public_update.forecast_comparison_refresh_required(manifest, data_dir))
            write_daily_reference(data_dir, "2026-07-31")
            self.assertTrue(public_update.forecast_comparison_refresh_required(manifest, data_dir))

    def test_long_observation_gap_requires_backfill(self):
        self.assertTrue(
            public_update.realtime_backfill_required(
                "2026-07-27T16:00:00+09:00",
                "2026-07-28T12:10:00+09:00",
            )
        )
        self.assertFalse(
            public_update.realtime_backfill_required(
                "2026-07-28T12:00:00+09:00",
                "2026-07-28T12:10:00+09:00",
            )
        )

    def test_gap_backfill_preserves_full_retention_window(self):
        calls: list[list[str]] = []
        with (
            mock.patch.object(
                public_update,
                "read_json",
                return_value={"latest_time": "2026-07-27T16:00:00+09:00"},
            ),
            mock.patch.object(
                public_update,
                "fetch_text",
                return_value="2026-07-28T12:10:00+09:00",
            ),
            mock.patch.object(public_update, "run", side_effect=lambda args: calls.append(args)),
        ):
            public_update.refresh_realtime_observations("/usr/bin/python3")

        backfill = calls[0]
        self.assertIn("--backfill-series-only", backfill)
        self.assertEqual(backfill[backfill.index("--days") + 1], "7")

    def test_observations_then_extremes_run_before_forecast_probe(self):
        events: list[str] = []

        def record_run(args):
            events.append(Path(args[1]).name)

        with (
            mock.patch.object(public_update, "run", side_effect=record_run),
            mock.patch.object(public_update, "daily_observations_are_current", return_value=True),
            mock.patch.object(public_update, "fetch_text", return_value="2026-07-28T12:10:00+09:00"),
            mock.patch.object(
                public_update,
                "read_json",
                return_value={"latest_time": "2026-07-28T12:00:00+09:00"},
            ),
            mock.patch.object(
                public_update,
                "forecast_refresh_due",
                side_effect=lambda: events.append("forecast_probe") or False,
            ),
            mock.patch.object(
                public_update,
                "suikei_refresh_due",
                side_effect=lambda: events.append("suikei_probe") or False,
            ),
            mock.patch.object(public_update, "prune_unreferenced_data"),
        ):
            public_update.main()

        extremes_index = events.index("update_temperature_distribution_extremes.py")
        realtime_index = events.index("update_temperature_distribution_realtime_observations.py")
        forecast_index = events.index("forecast_probe")
        self.assertLess(realtime_index, extremes_index)
        self.assertLess(extremes_index, forecast_index)


if __name__ == "__main__":
    unittest.main()
