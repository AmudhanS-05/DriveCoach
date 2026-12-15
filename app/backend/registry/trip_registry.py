# backend/registry/trip_registry.py

from pathlib import Path
import pandas as pd

from backend.processing.merger import merge_sensor_csvs
from backend.processing.severity import build_llm_summary, assign_severity
from backend.processing.report import compose_coach_report
from backend.llm.feedback_cache import get_or_generate
import threading
# from backend.llm.llm_engine import is_initialized

# if not is_initialized():
#     raise RuntimeError("LLM not initialized at app startup")
MAX_SEGMENTS = 15

# Parsed trips are memoized process-wide (keyed by file modification times),
# so repeated calls don't re-read ~800k CSV rows and recompute every window.
_trip_df_cache = {}
_raw_csv_cache = {}
_df_cache_lock = threading.Lock()


def _mtimes(*paths):
    return tuple(p.stat().st_mtime_ns for p in paths)

class TripRegistry:
    """
    Central access point for trip-level operations.
    """

    def __init__(self, data_root: Path):
        self.data_root = Path(data_root)

    # --------------------------------------------------
    # Discovery
    # --------------------------------------------------

    def list_drivers(self):
        return sorted(
            p.name for p in self.data_root.iterdir()
            if p.is_dir()
        )

    def list_trips(self, driver_id: str):
        driver_dir = self.data_root / driver_id
        if not driver_dir.exists():
            return []

        return sorted(
            p.name for p in driver_dir.iterdir()
            if p.is_dir()
        )

    # --------------------------------------------------
    # Core pipeline
    # --------------------------------------------------

    def process_trip(self, driver_id: str, trip_id: str):
        """
        Legacy pipeline: analyze FIRST segment only.
        """
        segments = self.list_segments(driver_id, trip_id)

        if not segments:
            return []

        first_idx = segments[0]
        return [self.process_trip_segment(driver_id, trip_id, first_idx)]

            

    # --------------------------------------------------
    # Debug helpers
    # --------------------------------------------------

    def debug_trip(self, driver_id: str, trip_id: str, n=1):
        """
        Runs first n windows without calling the LLM.
        """

        from backend.llm import llm_engine
        old_stub = llm_engine.USE_STUB
        llm_engine.USE_STUB = True

        try:
            data = self.process_trip(driver_id, trip_id)
            return data[:n]
        finally:
            llm_engine.USE_STUB = old_stub

    def list_segments(self, driver_id: str, trip_id: str) -> int:
        """
        Return number of segments for a trip.
        """
        df = self._load_trip_df(driver_id, trip_id)

        # each row == one 30s window
        return list(df.index)

    def process_trip_segment(self, driver_id: str, trip_id: str, idx: int):
        df = self._load_trip_df(driver_id, trip_id)

        if idx not in df.index:
            raise ValueError("Invalid segment index")

        row_dict = df.loc[idx].to_dict()

        summary = build_llm_summary(row_dict)
        severity = assign_severity(row_dict)
        print(f">>> Calling Coach LLM for trip {trip_id}, window {idx}")
        coaching = get_or_generate(driver_id, trip_id, idx, summary, severity, True)
        
        print(f">>> ABOUT TO LOG TO DB: driver={driver_id}, trip={trip_id}, idx={idx}, coaching={repr(coaching[:60])}")

        return {
            "window_index": idx,
            "severity": severity,
            "summary": summary,
            "coaching": coaching,
            # Trip-level, severity-specific layout for the coach dashboard.
            "report": compose_coach_report(row_dict, severity, coaching),
        }
    
    def _load_trip_df(self, driver_id: str, trip_id: str):
        """
        Load and merge sensor CSVs into a dataframe.
        Each row corresponds to one 30s segment.
        """
        trip_dir = self.data_root / driver_id / trip_id

        if not trip_dir.exists():
            raise FileNotFoundError(f"Trip not found: {trip_dir}")

        loc = trip_dir / "location_data.csv"
        acc = trip_dir / "accelerometer_data.csv"
        gyro = trip_dir / "gyroscope_data.csv"

        for f in (loc, acc, gyro):
            if not f.exists():
                raise FileNotFoundError(f"Missing file: {f.name}")

        cache_key = (str(trip_dir), _mtimes(loc, acc, gyro))
        with _df_cache_lock:
            df = _trip_df_cache.get(cache_key)
        if df is not None:
            return df

        # 🔑 single source of truth for segmentation
        df = merge_sensor_csvs(loc, acc, gyro, max_segments=MAX_SEGMENTS)

        with _df_cache_lock:
            _trip_df_cache[cache_key] = df
        return df

    def _load_raw_csvs(self, loc, acc, gyro):
        cache_key = (str(loc.parent), _mtimes(loc, acc, gyro))
        with _df_cache_lock:
            cached = _raw_csv_cache.get(cache_key)
        if cached is not None:
            return cached

        frames = tuple(
            pd.read_csv(f, parse_dates=["timestamp"]).set_index("timestamp").sort_index()
            for f in (loc, acc, gyro)
        )
        with _df_cache_lock:
            _raw_csv_cache[cache_key] = frames
        return frames

    def get_raw_sensor_snapshot(self, driver_id: str, trip_id: str, idx: int) -> str:
        """
        Returns a human-readable snapshot of the ACTUAL raw accelerometer,
        gyroscope, and location values for the exact 30-second window of this segment.
        Used only for the Driver Dashboard transparency box.
        """
        from datetime import timedelta
        from backend.processing.merger import WINDOW_SECONDS

        trip_dir = self.data_root / driver_id / trip_id
        if not trip_dir.exists():
            return "Raw data folder not found"

        loc = trip_dir / "location_data.csv"
        acc = trip_dir / "accelerometer_data.csv"
        gyro = trip_dir / "gyroscope_data.csv"

        try:
            location_df, accel_df, gyro_df = self._load_raw_csvs(loc, acc, gyro)
        except Exception as e:
            return f"Could not load raw CSVs: {e}"

        timestamps = location_df.index
        if idx >= len(timestamps):
            return "Segment index out of range"

        start_time = timestamps[idx]
        end_time = start_time + timedelta(seconds=WINDOW_SECONDS)

        accel_win = accel_df[start_time:end_time]
        gyro_win = gyro_df[start_time:end_time]
        loc_win = location_df[start_time:end_time]

        if accel_win.empty or gyro_win.empty:
            return "No raw sensor data available for this segment"

        return f"""Raw Sensor Snapshot (30s window)
Accelerometer:
• X (lateral):  min {accel_win['accelerationX'].min():.2f}g   max {accel_win['accelerationX'].max():.2f}g   mean {accel_win['accelerationX'].mean():.2f}g
• Y (brake/accel): min {accel_win['accelerationY'].min():.2f}g   max {accel_win['accelerationY'].max():.2f}g   mean {accel_win['accelerationY'].mean():.2f}g
• Z (vertical):  min {accel_win['accelerationZ'].min():.2f}g   max {accel_win['accelerationZ'].max():.2f}g   mean {accel_win['accelerationZ'].mean():.2f}g

Gyroscope:
• RotationRateZ (yaw): min {gyro_win['rotationRateZ'].min():.2f}°/s   max {gyro_win['rotationRateZ'].max():.2f}°/s   mean {gyro_win['rotationRateZ'].mean():.2f}°/s

Location:
• GPS points: {len(loc_win)}
• Speed range: {loc_win['speed'].min()*3.6:.1f}–{loc_win['speed'].max()*3.6:.1f} km/h
• Time window: {start_time} → {end_time}
"""

    def list_segment_severities(self, driver_id: str, trip_id: str):
        """
        Returns severity per segment without calling the LLM.
        """
        df = self._load_trip_df(driver_id, trip_id)

        results = []
        for idx, row in df.iterrows():
            row_dict = row.to_dict()
            severity = assign_severity(row_dict)

            results.append({
                "segment_index": idx,
                "severity": severity
            })

        return results

