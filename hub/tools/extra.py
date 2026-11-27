"""Aggregator for the round-2 tool families (math, files, system, documents, git, http).

Each family module exposes ``TOOL_DEFINITIONS`` and ``run(name, args, origin_device_id)``
(sync or async); this module concatenates the schemas and routes a call by tool name.
"""
from __future__ import annotations

import asyncio
import inspect

from hub.tools import calc, course_tools, docs_write, fileops, git_local, http_request, math_cas, quiz_tools, scene_tools, study_tools, watch_tools

_FAMILIES: list = [calc, fileops, docs_write, git_local, http_request, watch_tools, course_tools, study_tools, quiz_tools, scene_tools, math_cas]
from hub.tools import handoff_tools  # noqa: E402  (R2-01 H1)
_FAMILIES.append(handoff_tools)
from hub.tools import lecture_tools  # noqa: E402  (R2-04 P1)
_FAMILIES.append(lecture_tools)
from hub.tools import capture_tools  # noqa: E402  (R2-02 Q2)
_FAMILIES.append(capture_tools)
from hub.tools import mail_tools  # noqa: E402  (R2-03 M2)
_FAMILIES.append(mail_tools)
from hub.tools import assignment_tools  # noqa: E402  (R2-05 A2)
_FAMILIES.append(assignment_tools)
from hub.tools import screen_context  # noqa: E402  (R2-07 L2)
_FAMILIES.append(screen_context)
from hub.tools import machine_health  # noqa: E402  (R2-09 D2)
_FAMILIES.append(machine_health)
from hub.tools import livecams_tools  # noqa: E402  (live view: view-only public streams)
_FAMILIES.append(livecams_tools)
from hub.tools import autonomy_tools  # noqa: E402  (R16 explain_action)
_FAMILIES.append(autonomy_tools)
from hub.tools import live_ingest_tools  # noqa: E402  (live ingest L7: look at public feeds)
_FAMILIES.append(live_ingest_tools)
from hub.tools import watch_change_tools  # noqa: E402  (watch_add/list/remove, lane W3)
_FAMILIES.append(watch_change_tools)
from hub.tools import plan_tools  # noqa: E402  (lane P3: plan_propose; dispatched by registry._async_dispatch, not extra.dispatch)
_FAMILIES.append(plan_tools)
from hub.tools import checkpoint_tools  # noqa: E402  (lane C4: checkpoint_list/rollback; dispatched by registry with attended from the approval record)
_FAMILIES.append(checkpoint_tools)
from hub.tools import files_meta  # noqa: E402  (W1-a: file_find/recent_files/file_tail/file_diff/archive_list/trash_list)
_FAMILIES.append(files_meta)
from hub.tools import data_tools  # noqa: E402  (W1-b: xlsx_read/table_query/json_query/stats_describe)
_FAMILIES.append(data_tools)
from hub.tools import meta_tools, recall_tools  # noqa: E402  (W1-c meta/recall read tools)
_FAMILIES.extend([meta_tools, recall_tools])
from hub.tools import time_tools  # noqa: E402  (W1-e)
_FAMILIES.append(time_tools)
from hub.tools import netdiag  # noqa: E402  (W1-d: ping/dns_lookup/traceroute/tailscale_status/hub_doctor/cert_check)
_FAMILIES.append(netdiag)
from hub.tools import transcribe_tools  # noqa: E402  (W2-b: transcribe_file, background lane)
_FAMILIES.append(transcribe_tools)
from hub.tools import chart_tools  # noqa: E402  (W2-c: chart_make; writes only via hub.artifacts)
_FAMILIES.append(chart_tools)
from hub.tools import pdf_tools  # noqa: E402  (W2-d: pdf_pages/doc_outline/doc_convert)
_FAMILIES.append(pdf_tools)
from hub.tools import system_read  # noqa: E402  (W2-e system read tools)
_FAMILIES.append(system_read)
from hub.tools import vision_tools  # noqa: E402  (W2-a: ocr_text/image_describe/qr_read)
_FAMILIES.append(vision_tools)
from hub.tools import dev_read  # noqa: E402  (W3-e: code_search/package_info/dep_audit/regex_test/json_validate)
_FAMILIES.append(dev_read)
from hub.tools import files_tidy  # noqa: E402  (W4-d: trash_restore/folder_tidy_plan/disk_cleanup_plan)
_FAMILIES.append(files_tidy)
from hub.tools import git_write  # noqa: E402  (W4-a: git_commit/git_branch/git_undo)
_FAMILIES.append(git_write)
from hub.tools import dev_run  # noqa: E402  (W4-b: run_tests/lint_run; setting dev_projects)
_FAMILIES.append(dev_run)
from hub.tools import doc_edit  # noqa: E402  (W4-c: doc_edit/xlsx_write/image_edit; checkpointed in-place writes)
_FAMILIES.append(doc_edit)
from hub.tools import forge_tools  # noqa: E402  (F4-a: forge_* management tools; Labs tool_forge + forge.enabled() hide them)
_FAMILIES.append(forge_tools)
from hub.tools import attachment_tools  # noqa: E402  (TL-02: attachment_read)
_FAMILIES.append(attachment_tools)
from hub.tools import ee_calc  # noqa: E402  (W6-01: ee_calc/fixed_point/bits_tool/constants/eng_ref)
_FAMILIES.append(ee_calc)
from hub.tools import hw_read  # noqa: E402  (W6-02)
_FAMILIES.append(hw_read)
from hub.tools import study_calc  # noqa: E402  (W6-03)
_FAMILIES.append(study_calc)
from hub.tools import life_tools  # noqa: E402  (W6-04)
_FAMILIES.append(life_tools)
from hub.tools import system_read2  # noqa: E402  (W6-08)
_FAMILIES.append(system_read2)
from hub.tools import lan_tools  # noqa: E402  (W6-08)
_FAMILIES.append(lan_tools)
from hub.tools import iris_tools  # noqa: E402  (W6-05)
_FAMILIES.append(iris_tools)
from hub.tools import hdl_tools  # noqa: E402  (W6-06: hdl_lint/hdl_sim_run/yosys_estimate)
_FAMILIES.append(hdl_tools)
from hub.tools import kicad_tools  # noqa: E402  (W6-07: kicad_export/kicad_check)
_FAMILIES.append(kicad_tools)
from hub.tools import desktop_tools  # noqa: E402  (W6-09: file_open/app_close/brightness/printers_list/print_file/open_in_editor/window_layout/folder_rules_preview)
_FAMILIES.append(desktop_tools)
from hub.tools import dev_read2  # noqa: E402  (W6-10: code_outline/sqlite_query/ci_status/...)
_FAMILIES.append(dev_read2)
from hub.tools import reference_tools  # noqa: E402  (W6-11: wiki_lookup/wikidata_entity/define_word/book_lookup/place_lookup)
_FAMILIES.append(reference_tools)
from hub.tools import scholar_tools  # noqa: E402  (W6-12: paper_search/crossref_lookup/citation_format/arxiv_pdf)
_FAMILIES.append(scholar_tools)
from hub.tools import world_tools  # noqa: E402  (W6-13: fx_rate/crypto_quote/holidays_list/sky_times/hn_top/stackexchange_search)
_FAMILIES.append(world_tools)
from hub.tools import composite_tools  # noqa: E402  (W6-16: todo_all/calendar_conflicts/contact_card/mail_thread_summary/newsletter_list)
_FAMILIES.append(composite_tools)
from hub.tools import bench_tools  # noqa: E402  (W6-18: serial_log/logic_decode/filter_design/sensor_history)
_FAMILIES.append(bench_tools)
from hub.tools import doc_helpers  # noqa: E402  (W6-20: datasheet_extract/cards_export/translate_text/source_compare/web_extract/notes_link_suggest)
_FAMILIES.append(doc_helpers)
from hub.tools import media_tools  # noqa: E402  (W6-17: now_playing/audio_analyze/media_find/photo_find/qr_make/speak_to_file/media_clip/podcast_fetch/read_aloud/tts_voices/wake_word_score)
_FAMILIES.append(media_tools)
# FAMILIES-APPEND
from hub.tools import serial_tools  # noqa: E402  (W4-e: serial_ports/serial_read/serial_write/fpga_status, Labs fpga)
_FAMILIES.append(serial_tools)

TOOL_DEFINITIONS: list[dict] = [d for m in _FAMILIES for d in m.TOOL_DEFINITIONS]
_OWNER = {d["function"]["name"]: m for m in _FAMILIES for d in m.TOOL_DEFINITIONS}
EXTRA_TOOL_NAMES = frozenset(_OWNER)


async def dispatch(name: str, args: dict, origin_device_id: str | None = None) -> dict:
    module = _OWNER.get(name)
    if module is None:
        return {"ok": False, "error": f"unknown tool: {name}"}
    if module is calc:
        out = module.run(name, args)
    elif inspect.iscoroutinefunction(module.run):
        out = module.run(name, args, origin_device_id)
    elif module in (time_tools, recall_tools, ee_calc):   # sync, input-driven work: keep it off the event loop
        out = await asyncio.to_thread(module.run, name, args, origin_device_id)
    else:
        out = module.run(name, args, origin_device_id)
    if inspect.isawaitable(out):
        out = await out
    return out if isinstance(out, dict) else {"ok": False, "error": f"{name} returned no result"}
