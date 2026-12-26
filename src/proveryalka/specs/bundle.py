"""Неизменяемый языконезависимый Spec Bundle v1 (Source of Truth для кодинг-агента, MCP и Judge)."""
from __future__ import annotations

import hashlib
import io
import json
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..behavior import BehavioralModel, evaluate, initial_state, step
from ..behavior.contracts import BooleanDomain, EnumDomain, IntegerDomain
from ..checker.export import export_specification
from ..checker.tla import UnsupportedConstruct
from ..codegen.explore import explore
from ..codegen.render import conformance_data
from ..services import ServiceError
from ..storage.codegen import verification_snapshot
from ..storage.sqlite import encode, now
from ..verification import spec_hash
from ..verification.checker import usable_property_results
from ..verification.contracts import VerificationReport

MAX_ANCESTOR_DEPTH = 20
ALL_SECTIONS = ("manifest", "spec_md", "model", "tla", "tlc_report", "conformance", "regressions")


@dataclass(frozen=True)
class Provenance:
    version_id: str
    spec_hash: str


@dataclass(frozen=True)
class SpecBundle:
    bundle_id: str
    bundle_hash: str
    review_hash: str
    conformance_sha256: str
    model_ref: dict[str, Any]
    approved: bool
    manifest: dict[str, Any]
    spec_md: str
    model: BehavioralModel
    version: dict[str, Any]
    tlc_report: dict[str, Any]
    conformance: dict[str, Any]
    regressions: list[dict[str, Any]]
    tla_files: list[dict[str, str]]
    files: dict[str, bytes]

    def matches_review(self, report: dict[str, Any]) -> bool:
        return report.get("review_hash") == self.review_hash


def _canonical_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _variable_schema(model: BehavioralModel) -> list[dict[str, Any]]:
    items = []
    for var in model.variables:
        dom = var.domain
        if isinstance(dom, BooleanDomain):
            domain_dict: dict[str, Any] = {"kind": "boolean"}
        elif isinstance(dom, IntegerDomain):
            domain_dict = {"kind": "integer", "minimum": dom.minimum, "maximum": dom.maximum}
        elif isinstance(dom, EnumDomain):
            domain_dict = {"kind": "enum", "values": list(dom.values)}
        else:
            domain_dict = dom.model_dump(mode="json")
        items.append({
            "id": var.id,
            "name": var.name,
            "domain": domain_dict,
            "initial_value": var.initial_value,
            "requirement_ids": list(var.requirement_ids),
        })
    return items


def replay_regression_traces(connection, current_version: dict[str, Any], current_model: BehavioralModel) -> list[dict[str, Any]]:
    """Собирает нарушенные TLC-трассы предков по parent_id и проигрывает их на текущей модели."""
    regressions: list[dict[str, Any]] = []
    seen_versions = {current_version["id"]}
    seen_traces: set[tuple[str, tuple[str, ...]]] = set()
    parent_id = current_version.get("parent_id")
    transitions_by_id = {t.id: t for t in current_model.transitions}
    current_initial = initial_state(current_model)

    depth = 0
    while parent_id and parent_id not in seen_versions and depth < MAX_ANCESTOR_DEPTH:
        seen_versions.add(parent_id)
        depth += 1
        row = connection.execute(
            "SELECT id,number,parent_id,spec_hash,json_extract(spec,'$.properties') AS properties "
            "FROM model_versions WHERE id=?", (parent_id,)
        ).fetchone()
        if row is None:
            break
        ancestor_id = row["id"]
        ancestor_number = row["number"]
        ancestor_hash = row["spec_hash"]
        property_ids = [prop["id"] for prop in json.loads(row["properties"])]
        parent_id = row["parent_id"]

        # Источник контрпримера — первый запуск, в котором он обнаружен.
        # Последующие повторы (включая неполные) не отменяют уже известные трассы.
        run_rows = connection.execute(
            "SELECT run_id,result_json FROM runs WHERE kind='check' AND version_id=? "
            "AND state='completed' AND result_json IS NOT NULL ORDER BY rowid ASC",
            (ancestor_id,),
        )
        for run_row in run_rows:
            try:
                report = VerificationReport.model_validate_json(run_row["result_json"])
            except ValidationError:
                continue
            if report.version_id != ancestor_id or report.spec_hash != ancestor_hash:
                continue
            for run_id, res in usable_property_results([(run_row["run_id"], report)], property_ids):
                if res.status != "PROPERTY_VIOLATED" or not res.trace:
                    continue
                steps = [s.transition_id for s in res.trace if s.transition_id]
                if not steps:
                    continue
                dedup_key = (res.property_id, tuple(steps))
                if dedup_key in seen_traces:
                    continue
                seen_traces.add(dedup_key)

                # Проигрываем трассу предка в текущей модели.
                state = dict(current_initial)
                replay_steps: list[dict[str, Any]] = []
                rejected_at: int | None = None
                rejected_code: str | None = None
                schema_changed = False

                for idx, tid in enumerate(steps):
                    transition = transitions_by_id.get(tid)
                    if transition is None:
                        schema_changed = True
                        expectation = "non_replayable_schema_changed"
                        replay_steps.append({
                            "step_index": idx,
                            "transition": tid,
                            "status": "rejected",
                            "code": "UNKNOWN_TRANSITION",
                        })
                        break
                    if not evaluate(transition.guard, state):
                        expectation = "rejected_at_step"
                        rejected_at = idx
                        rejected_code = "TRANSITION_NOT_ENABLED"
                        replay_steps.append({
                            "step_index": idx,
                            "transition": tid,
                            "status": "rejected",
                            "code": "TRANSITION_NOT_ENABLED",
                        })
                        break
                    try:
                        next_state = step(current_model, state, tid)
                    except ValueError:
                        expectation = "rejected_at_step"
                        rejected_at = idx
                        rejected_code = "EFFECT_OUT_OF_DOMAIN"
                        replay_steps.append({
                            "step_index": idx,
                            "transition": tid,
                            "status": "rejected",
                            "code": "EFFECT_OUT_OF_DOMAIN",
                        })
                        break
                    replay_steps.append({
                        "step_index": idx,
                        "transition": tid,
                        "status": "applied",
                        "next": next_state,
                    })
                    state = next_state
                else:
                    # При тех же действиях могли измениться начальное или промежуточные
                    # состояния. В JSON, в отличие от Python, False и 0 различны.
                    replayed = [current_initial, *(item["next"] for item in replay_steps)]
                    unchanged = encode(replayed) == encode([item.state for item in res.trace])
                    expectation = "unchanged_trajectory" if unchanged else "diverged_trajectory"

                regressions.append({
                    "source_version_number": ancestor_number,
                    "source_version_id": ancestor_id,
                    "source_check_run_id": run_id,
                    "property_id": res.property_id,
                    "steps": steps,
                    "executable": not schema_changed,
                    "expectation": expectation,
                    "rejected_at_step": rejected_at,
                    "expected_error_code": rejected_code,
                    "initial_state": current_initial,
                    "expected_steps": replay_steps,
                    "historical_trace": [
                        {"transition_id": s.transition_id, "state": s.state} for s in res.trace
                    ],
                })
    # Номера сценариев не должны зависеть от порядка выбора свойств и завершения проверок.
    regressions.sort(key=lambda r: (-r["source_version_number"], r["property_id"], r["steps"]))
    for index, reg in enumerate(regressions, 1):
        reg["id"] = f"reg-v{reg['source_version_number']}-{reg['property_id']}-{index}"
    return regressions


def _render_spec_md(
    model: BehavioralModel,
    model_ref: dict[str, Any],
    approved: bool,
    tlc_report: dict[str, Any],
    coverage: dict[str, Any],
    regressions: list[dict[str, Any]],
) -> str:
    lines = [
        f"# Spec Bundle: {model.name}",
        "",
        "Неизменяемый источник истины (Source of Truth) из «Проверялки».",
        "",
        "| Поле | Значение |",
        "|---|---|",
        f"| `model_id` | `{model_ref['model_id']}` |",
        f"| `version_number` | `{model_ref['version_number']}` |",
        f"| `version_id` | `{model_ref['version_id']}` |",
        f"| `spec_hash` | `{model_ref['spec_hash']}` |",
        f"| `approved` | `{approved}` |",
        f"| `tlc_state` | `{tlc_report['state']}` |",
        f"| `conformance_cases` | `{coverage['conformance_cases']}` (exhaustive={coverage['exhaustive']}) |",
        "",
    ]
    if model.requirements:
        lines.append("## Требования")
        lines.append("")
        for req in model.requirements:
            lines.append(f"- **{req.id}**: {req.text}")
        lines.append("")

    lines.append("## Переменные состояния")
    lines.append("")
    lines.append("| ID | Название | Домен | Начальное значение | Требования |")
    lines.append("|---|---|---|---|---|")
    for var in model.variables:
        dom = var.domain.model_dump(mode="json")
        reqs = ", ".join(var.requirement_ids) or "—"
        lines.append(f"| `{var.id}` | {var.name} | `{json.dumps(dom, ensure_ascii=False)}` | `{json.dumps(var.initial_value, ensure_ascii=False)}` | {reqs} |")
    lines.append("")

    lines.append("## Переходы (действия)")
    lines.append("")
    for tr in model.transitions:
        reqs = ", ".join(tr.requirement_ids) or "—"
        effects = ", ".join(f"`{eff.variable} := {json.dumps(eff.value.model_dump(mode='json'), ensure_ascii=False)}`" for eff in tr.effects) or "без изменений"
        lines.append(f"- **`{tr.id}`** ({tr.name}) — требования: {reqs}")
        lines.append(f"  - Guard: `{json.dumps(tr.guard.model_dump(mode='json'), ensure_ascii=False)}`")
        lines.append(f"  - Effects (одновременные по состоянию ДО действия): {effects}")
    lines.append("")

    if model.properties:
        lines.append("## Формальные свойства (TLC)")
        lines.append("")
        status_by_id = {p["property_id"]: p for p in tlc_report.get("properties", [])}
        for prop in model.properties:
            st = status_by_id.get(prop.id, {})
            lines.append(f"- **`{prop.id}`** (`{prop.kind}`) — статус TLC: `{st.get('status') or 'not_checked'}`")
            lines.append(f"  - {prop.name}: {prop.explanation}")
        lines.append("")

    if regressions:
        lines.append("## Регрессионные контрпримеры из предыдущих версий")
        lines.append("")
        descriptions = {
            "unchanged_trajectory": "последовательность состояний сохранилась",
            "diverged_trajectory": "последовательность состояний изменилась",
            "non_replayable_schema_changed": "переход отсутствует в текущей версии",
            "rejected_at_step": "отказ",
        }
        for reg in regressions:
            seq = " -> ".join(reg["steps"])
            result = descriptions[reg["expectation"]]
            if reg["rejected_at_step"] is not None:
                result += f" на шаге {reg['rejected_at_step'] + 1} (`{reg['expected_error_code']}`)"
            lines.append(f"- **`{reg['id']}`** (из v{reg['source_version_number']}, свойство `{reg['property_id']}`): `{seq}` → {result}")
        lines.append("")

    lines.extend([
        "## Контракт Conformance Oracle (`proveryalka-conformance/1.0`)",
        "",
        "Для подтверждения соответствия реализации формальной модели добавьте тонкий драйвер (~30–60 строк),",
        "который вызывает **реальный доменный код** и общается по NDJSON (`stdin` -> `stdout`):",
        "- `{\"protocol\":\"proveryalka-conformance/1.0\",\"op\":\"probe\"}` -> `{\"ok\":true,\"protocol\":\"proveryalka-conformance/1.0\",\"language\":\"...\",\"target_entry\":\"...\"}`",
        "  Для согласования протокола нужны `ok` и `protocol`. Сервер связывает проверку с версией модели самостоятельно. Поле `spec_hash` в ответе драйвера необязательно и не проверяется.",
        "- `{\"op\":\"initial_state\"}` -> `{\"status\":\"ok\",\"state\":{...}}`",
        "- `{\"op\":\"evaluate\",\"case_id\":\"...\",\"state\":{...},\"transition\":\"...\"}` -> `{\"case_id\":\"...\",\"status\":\"applied\",\"next\":{...}}` или `{\"case_id\":\"...\",\"status\":\"rejected\",\"code\":\"UNKNOWN_TRANSITION|TRANSITION_NOT_ENABLED|EFFECT_OUT_OF_DOMAIN|INVALID_STATE\"}`",
        "- `{\"op\":\"replay_trace\",\"trace_id\":\"...\",\"steps\":[...]}` -> `{\"trace_id\":\"...\",\"initial_state\":{...},\"steps\":[...]}`",
        "",
        "**Запрещено** читать `oracle/conformance.json` из production-кода или драйвера, либо дублировать автомат в драйвере в обход основного кода.",
        "",
    ])
    return "\n".join(lines)


class SpecBundleService:
    """Строит и верифицирует неизменяемый Spec Bundle v1 напрямую из SQLiteStore без Python-codegen."""

    def __init__(self, store):
        self.store = store

    def build_bundle(self, model_id: str, version_number: int) -> SpecBundle:
        with self.store.transaction() as connection:
            version = self.store._version(connection, model_id, version_number)
            tlc_report = verification_snapshot(connection, version)
            try:
                model = BehavioralModel.model_validate(version["spec"])
            except ValidationError as error:
                raise ServiceError(422, "MODEL_INVALID", "Stored behavioral model is invalid") from error
            computed_hash = spec_hash(model)
            if computed_hash != version["spec_hash"]:
                raise ServiceError(409, "SPEC_HASH_MISMATCH", "Stored model spec_hash does not match spec")
            regressions = replay_regression_traces(connection, version, model)

        model_ref = {
            "model_id": version["model_id"],
            "version_number": version["number"],
            "version_id": version["id"],
            "spec_hash": version["spec_hash"],
        }
        exploration = explore(model)
        provenance = Provenance(version_id=version["id"], spec_hash=version["spec_hash"])
        # Идентификаторы запусков остаются в отчётах TLC и истории, вне эталона.
        traces = [{k: v for k, v in trace.items() if k != "check_run_id"} for trace in tlc_report["traces"]]
        conformance = conformance_data(model, provenance, exploration, traces)
        conformance["variables"] = _variable_schema(model)
        conformance["transitions"] = [
            {"id": t.id, "name": t.name, "requirement_ids": list(t.requirement_ids)}
            for t in model.transitions
        ]
        regression_inputs = [
            {k: v for k, v in reg.items() if k != "source_check_run_id"}
            for reg in regressions
        ]
        conformance["regression_cases"] = [r for r in regression_inputs if r["executable"]]

        try:
            tla_files = export_specification(model, version_number)
        except UnsupportedConstruct:
            tla_files = []

        executable_regs = sum(1 for r in regressions if r["executable"])
        context_regs = len(regressions) - executable_regs
        coverage = {
            "reachable_states": len(exploration.states),
            "exhaustive": exploration.exhaustive,
            "boundary_states": exploration.boundary_states,
            "conformance_cases": len(conformance["rows"]),
            "invalid_state_cases": len(conformance["invalid_states"]),
            "current_traces": len(conformance["traces"]),
            "regression_counterexamples_executable": executable_regs,
            "regression_counterexamples_context_only": context_regs,
        }

        spec_md = _render_spec_md(model, model_ref, version["approved"], tlc_report, coverage, regressions)

        raw_files: dict[str, bytes] = {
            "SPEC.md": spec_md.encode("utf-8"),
            "model/behavioral_model.json": _canonical_bytes(model.model_dump(mode="json")),
            "verification/tlc_report.json": _canonical_bytes(tlc_report),
            "oracle/conformance.json": _canonical_bytes(conformance),
            "oracle/regression_counterexamples.json": _canonical_bytes({"regressions": regressions}),
        }
        for item in tla_files:
            raw_files[f"tla/{item['path']}"] = item["content"].encode("utf-8")

        file_entries = []
        hash_parts = []
        for path in sorted(raw_files):
            content = raw_files[path]
            digest = _sha256(content)
            role = (
                "doc" if path == "SPEC.md"
                else "model" if path.startswith("model/")
                else "verification" if path.startswith("verification/")
                else "oracle" if path == "oracle/conformance.json"
                else "regression" if path.startswith("oracle/")
                else "tla"
            )
            file_entries.append({"path": path, "role": role, "size": len(content), "sha256": digest})
            hash_parts.append(f"{path}:{digest}")

        bundle_hash = _sha256("\n".join(hash_parts).encode("utf-8"))
        bundle_id = "bnd_" + bundle_hash[:24]
        conformance_sha256 = _sha256(raw_files["oracle/conformance.json"])
        # Эталон уже включает модель (spec_hash) и трассы. Для Judge дополнительно
        # важны статусы свойств без трасс и контекстные регрессии. Согласование
        # версии проверяется отдельно при публикации.
        review_hash = _sha256(_canonical_bytes({
            "conformance_sha256": conformance_sha256,
            "tlc_statuses": {p["property_id"]: p["status"] for p in tlc_report["properties"]},
            "regressions": regression_inputs,
        }))

        kind_by_prop = {p.id: p.kind for p in model.properties}
        tlc_summary = {
            "state": tlc_report["state"],
            "properties": [
                {
                    "property_id": item["property_id"],
                    "kind": kind_by_prop.get(item["property_id"]),
                    "status": item["status"],
                    "check_run_id": item["check_run_id"],
                }
                for item in tlc_report["properties"]
            ],
        }

        manifest = {
            "schema_version": "1.0",
            "bundle_id": bundle_id,
            "created_at": now(),
            "model_ref": model_ref,
            "approved": version["approved"],
            "bundle_hash": bundle_hash,
            "conformance_sha256": conformance_sha256,
            "tlc_summary": tlc_summary,
            "coverage": coverage,
            "files": file_entries,
        }
        all_files = {**raw_files, "SPEC_BUNDLE.json": _canonical_bytes(manifest)}
        return SpecBundle(
            bundle_id=bundle_id,
            bundle_hash=bundle_hash,
            review_hash=review_hash,
            conformance_sha256=conformance_sha256,
            model_ref=model_ref,
            approved=version["approved"],
            manifest=manifest,
            spec_md=spec_md,
            model=model,
            version=version,
            tlc_report=tlc_report,
            conformance=conformance,
            regressions=regressions,
            tla_files=tla_files,
            files=all_files,
        )

    def build_zip(self, model_id: str, version_number: int) -> tuple[SpecBundle, bytes]:
        bundle = self.build_bundle(model_id, version_number)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(bundle.files):
                info = zipfile.ZipInfo(path, date_time=(2026, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(info, bundle.files[path])
        return bundle, buf.getvalue()

    @staticmethod
    def materialize(bundle: SpecBundle, target_dir: Path, *, readonly: bool = True, include_oracle: bool = True) -> Path:
        """Записывает Spec Bundle в директорию (для монтирования /spec:ro в песочницу)."""
        root = Path(target_dir)
        root.mkdir(parents=True, exist_ok=True)
        for rel_path, content in sorted(bundle.files.items()):
            if not include_oracle and rel_path.startswith("oracle/"):
                continue
            dest = root / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            if readonly:
                dest.chmod(0o444)
        if readonly:
            for folder in sorted((p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
                folder.chmod(0o555)
            root.chmod(0o555)
        return root

    @staticmethod
    def select_sections(
        bundle: SpecBundle,
        sections: list[str] | tuple[str, ...],
        *,
        conformance_offset: int = 0,
        conformance_limit: int = 200,
    ) -> dict[str, Any]:
        selected: dict[str, Any] = {}
        conformance_has_more = False
        for sec in sections:
            if sec == "manifest":
                selected["manifest"] = bundle.manifest
            elif sec == "spec_md":
                selected["spec_md"] = bundle.spec_md
            elif sec == "model":
                selected["model"] = bundle.model.model_dump(mode="json")
            elif sec == "tla":
                selected["tla"] = [{"path": f["path"], "content": f["content"]} for f in bundle.tla_files]
            elif sec == "tlc_report":
                selected["tlc_report"] = bundle.tlc_report
            elif sec == "regressions":
                selected["regressions"] = bundle.regressions
            elif sec == "conformance":
                rows = bundle.conformance["rows"]
                sliced = rows[conformance_offset: conformance_offset + conformance_limit]
                conformance_has_more = (conformance_offset + conformance_limit) < len(rows)
                selected["conformance"] = {
                    **bundle.conformance,
                    "rows": sliced,
                    "rows_total": len(rows),
                    "rows_offset": conformance_offset,
                    "rows_limit": conformance_limit,
                }
        return {
            "bundle_id": bundle.bundle_id,
            "bundle_hash": bundle.bundle_hash,
            "conformance_sha256": bundle.conformance_sha256,
            "model_ref": bundle.model_ref,
            "approved": bundle.approved,
            "sections": selected,
            "conformance_has_more": conformance_has_more,
            "http_download_path": f"/api/models/{bundle.model_ref['model_id']}/versions/{bundle.model_ref['version_number']}/spec-bundle.zip",
        }
