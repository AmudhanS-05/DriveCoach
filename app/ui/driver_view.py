import gradio as gr
from backend.state import global_state
from backend.services.driver_services import load_segment_severities_for_stream
from backend.processing.severity import build_llm_summary
from backend.llm.feedback_cache import get_or_generate
from pathlib import Path
from backend.registry.trip_registry import TripRegistry
from backend.db.db_writer import log_driver_response
from backend.processing.severity import build_llm_summary
import threading, re

TRIPS_ROOT = Path("data/trips")
_registry = TripRegistry(TRIPS_ROOT)
MAX_SEGMENTS = 15
_inflight = set()               # (driver_id, trip_id, idx) currently being generated
_inflight_lock = threading.Lock()
_segment_results = {}  # keyed by (driver_id, trip_id, idx) — never goes through gr.State

ALERT_SEVERITIES = {"high", "critical"}  # adjust to match your labels

# ── CHANGED: Added severity parameter + non-blocking lock + try/finally
def start_llm_for_segment(idx, summaries, llm_result_holder, severity, driver_id=None, trip_id=None, segments=None):
    result_key = (driver_id, trip_id, idx)
    if result_key in _segment_results:
        llm_result_holder["result"] = _segment_results[result_key]
        return
    with _inflight_lock:
        if result_key in _inflight:
            return  # already being generated; don't start a duplicate
        _inflight.add(result_key)

    def _run():
        try:
            summary = summaries[idx]
            # Served instantly from the feedback cache when pre-generated;
            # otherwise waits for the (shared, locked) LLM.
            coaching = get_or_generate(driver_id, trip_id, idx, summary, severity, False)
            llm_result_holder["result"] = coaching

            # Also store in module-level dict — immune to gr.State copying
            if driver_id and trip_id:
                _segment_results[(driver_id, trip_id, idx)] = coaching

            if driver_id and trip_id and segments and idx < len(segments):
                try:
                    # severity is now passed in, but we still log the same one for consistency
                    log_driver_response(
                        driver_id=driver_id,
                        trip_id=trip_id,
                        segment_index=int(idx),
                        severity=severity,           # ← using passed severity
                        summary=summary,
                        coaching=coaching,
                    )
                except Exception as e:
                    print(f"[DB_WRITER] log_driver_response error (non-fatal): {e}")
        except Exception as e:
            print(f"[DRIVER_VIEW] feedback generation failed for segment {idx}: {e}")
        finally:
            with _inflight_lock:
                _inflight.discard(result_key)

    t = threading.Thread(target=_run, daemon=True)
    t.start()

def build_driver_view():
    with gr.Column(elem_classes=["fixed-width-container"]):
        gr.Markdown("# Driver Dashboard", elem_classes=["center-header_driver"])
        gr.Markdown("Live feedback about driving behaviour.")
        gr.Markdown("---")
        start_btn = gr.Button("Start Trip", variant="primary")
        stop_btn = gr.Button("Stop Trip", variant="secondary")

        segment_dropdown = gr.Dropdown(
            choices=["Waiting for stream..."],
            label="Current Trip",
            interactive=False
        )
        gr.Markdown("---")
        
        output_box = gr.HTML("<h3>Driving Behaviour Feedback</h3>", elem_classes=["feedback-box"], visible=True)

    current_trip_state = gr.State(None)
    next_llm_idx_state = gr.State(None)
    next_llm_result_state = gr.State(None)
    segment_summaries_state = gr.State(None)
    segment_stream_state = gr.State([])   # list of severities
    segment_pointer_state = gr.State(0)   # current index
    streaming_state = gr.State(False)
    trip_df_state = gr.State(None)
    refresh_state = gr.State(0)

    
    # ── Inside build_driver_view() ── keep all your existing code until these two functions

    def start_streaming():
        driver_id = global_state.current_user_id
        print(f">>> DRIVER VIEW: starting stream for driver={driver_id}")

        if not driver_id:
            return [], 0, None, None, gr.update(choices=["Waiting for stream..."], value="Waiting for stream..."), gr.update(value="<h3>Driving Behaviour Feedback</h3><p>❌ No driver ID</p>"), False, None, None, None

        driver_dir = TRIPS_ROOT / driver_id
        if not driver_dir.exists():
            return [], 0, None, None, gr.update(choices=["Waiting for stream..."], value="Waiting for stream..."), gr.update(value="<h3>Driving Behaviour Feedback</h3><p>❌ No trips directory</p>"), False, None, None, None

        raw_trips = sorted([p.name for p in driver_dir.iterdir() if p.is_dir()])
        if not raw_trips:
            return [], 0, None, None, gr.update(choices=["Waiting for stream..."], value="Waiting for stream..."), gr.update(value="<h3>Driving Behaviour Feedback</h3><p>❌ No trips available</p>"), False, None, None, None

        trip_id = raw_trips[0]
        df = _registry._load_trip_df(driver_id, trip_id)
        segments = load_segment_severities_for_stream(driver_id, trip_id)
        summaries = {
            i: build_llm_summary(df.iloc[i].to_dict())
            for i in range(len(segments))
        }
        if not segments:
            return [], 0, None, None, gr.update(choices=["Waiting for stream..."], value="Waiting for stream..."), gr.update(value="<h3>Driving Behaviour Feedback</h3><p>❌ No Trips</p>"), False, None, None, None

        # ── NEW: show "Processing" state immediately ──
        processing_label = "Segment 1 — Processing feedback..."
        dropdown_update = gr.update(choices=[processing_label], value=processing_label)

        permission_and_test_script = """
        <img src="x" style="display:none" onerror="
        (function() {
            const existing = document.getElementById('severity-alert-banner');
            if (existing) existing.remove();

            const banner = document.createElement('div');
            banner.id = 'severity-alert-banner';
            banner.innerHTML = '🟢 Alert notifications active';
            banner.style.cssText = `
                position: fixed;
                bottom: 20px;
                right: 20px;
                background: rgba(40, 40, 40, 0.85);
                color: #aaaaaa;
                font-size: 12px;
                font-weight: normal;
                padding: 8px 14px;
                border-radius: 6px;
                z-index: 99999;
                box-shadow: 0 2px 8px rgba(0,0,0,0.3);
            `;

            document.body.appendChild(banner);
            setTimeout(() => {
                banner.style.transition = 'opacity 1s ease';
                banner.style.opacity = '0';
                setTimeout(() => banner.remove(), 1000);
            }, 2000);
        })()
        ">
        """
        feedback_update = gr.update(
                value=(
                "<h3>Driving Behaviour Feedback</h3>"
                "<p> Analyzing driving behavior for Segment 1...</p>"
                + permission_and_test_script
            )
        )

        holder = {"result": None}
        first_severity = segments[0]["severity"] if segments else None
        start_llm_for_segment(0, summaries, holder, first_severity, driver_id=driver_id, trip_id=trip_id, segments=segments)

        return (
            segments, 0, trip_id, dropdown_update, feedback_update,
            True, df, summaries, 0, holder
        )


    def stop_streaming():
        return (
            [],                  # segment_stream_state
            0,                   # segment_pointer_state
            None,                # current_trip_state
            gr.update(choices=["Waiting for stream..."], value="Waiting for stream..."),  # segment_dropdown
            gr.update(value="<h3>Driving Behaviour Feedback</h3>"),  # output_box
            False,                # streaming_state (stop streaming)
            None
        )


    def advance_segment_stream(segments, idx, trip_id, streaming, df, summaries, next_llm_idx, next_llm_result):
        if not streaming or not segments:
            return idx, gr.update(), gr.update(), next_llm_idx, next_llm_result

        driver_id = global_state.current_user_id
        key = (driver_id, trip_id, idx) if driver_id and trip_id else None

        # ── Result for CURRENT segment is ready ──
        if key and key in _segment_results:
            severity = segments[idx]["severity"]
            full_label = f"Segment {idx + 1} — Severity: {severity}"

            # Raw LLM summary (exact input the model received)
            summary_text = summaries[idx] if summaries and idx < len(summaries) else "No summary available"
            summary_text = summary_text.replace("(30s segment)", "").strip()
            summary_text = re.sub(r"\(variance [^)]+\)", "", summary_text).strip()
            # Raw Accelerometer, Gyroscope & Location values
            raw_snapshot = ""
            if hasattr(_registry, 'get_raw_sensor_snapshot'):
                raw_snapshot = _registry.get_raw_sensor_snapshot(driver_id, trip_id, idx)
            else:
                raw_snapshot = "Raw sensor snapshot function not available"

            notification_script = ""
            if severity.lower() in ALERT_SEVERITIES:
                print(f"NOTIFICATION: {severity}")
                notification_script = f"""
                <img src="x" style="display:none" onerror="
                    (function() {{
                        // --- Sound (programmatic beep, no file needed) ---
                        try {{
                            const ctx = new (window.AudioContext || window.webkitAudioContext)();
                            const osc = ctx.createOscillator();
                            const gain = ctx.createGain();
                            osc.connect(gain);
                            gain.connect(ctx.destination);
                            osc.type = 'sine';
                            osc.frequency.setValueAtTime(880, ctx.currentTime);
                            gain.gain.setValueAtTime(0.5, ctx.currentTime);
                            gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 1);
                            osc.start(ctx.currentTime);
                            osc.stop(ctx.currentTime + 1);
                        }} catch(e) {{ console.warn('Audio failed:', e); }}

                        // --- Banner ---
                        const existing = document.getElementById('severity-alert-banner');
                        if (existing) existing.remove();

                        const banner = document.createElement('div');
                        banner.id = 'severity-alert-banner';
                        banner.innerHTML = '⚠️ HIGH SEVERITY DETECTED — Segment {idx + 1}: {severity}';
                        banner.style.cssText = `
                            position: fixed;
                            top: 20px;
                            left: 50%;
                            transform: translateX(-50%);
                            background: #ff4444;
                            color: white;
                            font-size: 18px;
                            font-weight: bold;
                            padding: 16px 32px;
                            border-radius: 10px;
                            z-index: 99999;
                            box-shadow: 0 4px 20px rgba(0,0,0,0.4);
                            animation: fadeout 4s forwards;
                        `;

                        // Auto-dismiss after 4 seconds
                        document.body.appendChild(banner);
                        setTimeout(() => banner.remove(), 4000);
                    }})();
                ">
                """

            feedback_html = f"""
            <h3>Driving Behaviour Feedback</h3>
            
            <details style="margin-bottom: 16px;">
                <summary style="cursor:pointer; font-weight:600; color:#666;">
                    Sensor Summary 
                </summary>
                <pre style="background:#f8f8f8; padding:12px; border-radius:6px; font-size:13px; overflow:auto; max-height:220px; white-space: pre-wrap;">
{summary_text}
                </pre>
            </details>

            <details style="margin-bottom: 16px;">
                <summary style="cursor:pointer; font-weight:600; color:#555;">
                    Raw Accelerometer, Gyroscope & Location Values
                </summary>
                <pre style="background:#f4f4f4; padding:10px; border-radius:6px; font-size:12.5px; line-height:1.4; overflow:auto;">
{raw_snapshot}
                </pre>
            </details>

            <h4 style="margin: 16px 0 8px 0;">Coach’s Feedback</h4>
            <p style="white-space: pre-wrap; line-height:1.5;">{_segment_results[key]}</p>

            """ + notification_script

            # Move forward
            next_idx = min(idx + 1, len(segments) - 1)

            # Pre-fetch next segment
            next_key = (driver_id, trip_id, next_idx)
            if next_idx != idx and next_key not in _segment_results:
                holder = {"result": None}
                lookahead_severity = segments[next_idx]["severity"]
                start_llm_for_segment(
                    next_idx, summaries, holder, lookahead_severity,
                    driver_id=driver_id, trip_id=trip_id, segments=segments
                )
                next_llm_idx = next_idx
                next_llm_result = holder

            return (
                next_idx,
                gr.update(choices=[full_label], value=full_label),
                gr.update(value=feedback_html),
                next_llm_idx,
                next_llm_result
            )

        # ── Still waiting for current segment ──
        else:
            if key and next_llm_idx != idx:
                holder = {"result": None}
                start_llm_for_segment(
                    idx, summaries, holder, segments[idx]["severity"],
                    driver_id=driver_id, trip_id=trip_id, segments=segments
                )
                return idx, gr.update(), gr.update(), idx, holder

            return idx, gr.update(), gr.update(), next_llm_idx, next_llm_result
    def reset_driver_view():
        return (
            [], [], None,
            gr.update(choices=["Waiting for stream..."], value="Waiting for stream..."),
            gr.update(value="<h3>Driving Behaviour Feedback</h3>"),
            False, None, None, None, None
        )

    # All your .click() and .tick() bindings remain exactly the same
    # (no changes needed there)

    start_btn.click(
        fn=start_streaming,
        inputs=[],
        outputs=[
            segment_stream_state,
            segment_pointer_state,
            current_trip_state,
            segment_dropdown,
            output_box,
            streaming_state,
            trip_df_state,
            segment_summaries_state,
            next_llm_idx_state,
            next_llm_result_state
        ],
        show_progress=False
    )
    stop_btn.click(
        fn=stop_streaming,
        inputs=[],
        outputs=[
            segment_stream_state,
            segment_pointer_state,
            current_trip_state,
            segment_dropdown,
            output_box,
            streaming_state,
            trip_df_state
        ],
        show_progress=False
    )
    refresh_state.change(
        fn=reset_driver_view,
        inputs=[],
        outputs=[
            segment_stream_state,
            segment_pointer_state,
            current_trip_state,
            segment_dropdown,
            output_box,
            streaming_state,
            trip_df_state,
            segment_summaries_state,
            next_llm_idx_state,
            next_llm_result_state
        ],
        show_progress=False
    )


    logout_btn = gr.Button("Logout", elem_classes=["logout-btn"])

    STREAM_INTERVAL_SEC = 10.0  # 🔧 adjust freely

    gr.Timer(STREAM_INTERVAL_SEC).tick(
        fn=advance_segment_stream,
        inputs=[
            segment_stream_state,
            segment_pointer_state,
            current_trip_state,
            streaming_state,
            trip_df_state,
            segment_summaries_state,
            next_llm_idx_state,
            next_llm_result_state 
        ],
        outputs=[
            segment_pointer_state,
            segment_dropdown,
            output_box,
            next_llm_idx_state,
            next_llm_result_state
        ],
        show_progress=False
    )

    return refresh_state, logout_btn