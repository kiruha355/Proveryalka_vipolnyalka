"""HTTP-эндпоинты для неизменяемого Spec Bundle v1 и отчётов Conformance Oracle."""
from __future__ import annotations

from fastapi import APIRouter, Query
from fastapi.responses import Response

from ..contracts import ErrorResponse
from ..services import ServiceError
from ..specs.bundle import ALL_SECTIONS, SpecBundleService
from ..specs.conformance import ConformanceService


def create_specs_router(store, bundle_service: SpecBundleService | None = None,
                        conformance_service: ConformanceService | None = None) -> APIRouter:
    bundles = bundle_service or SpecBundleService(store)
    conformance = conformance_service or ConformanceService(store, bundles)
    router = APIRouter(tags=["spec-bundle"])
    errors = {code: {"model": ErrorResponse} for code in (404, 409, 422, 503)}

    @router.get("/api/models/{model_id}/versions/{number}/spec-bundle", responses=errors)
    def get_spec_bundle(
        model_id: str,
        number: int,
        sections: str = Query("manifest,spec_md,tlc_report,regressions"),
        conformance_offset: int = Query(0, ge=0),
        conformance_limit: int = Query(200, ge=1, le=1000),
    ):
        requested = [s.strip() for s in sections.split(",") if s.strip()]
        invalid = [s for s in requested if s not in ALL_SECTIONS]
        if not requested or invalid:
            raise ServiceError(422, "INVALID_REQUEST", f"Unsupported sections: {', '.join(invalid) or 'empty'}")
        bundle = bundles.build_bundle(model_id, number)
        return bundles.select_sections(
            bundle, requested, conformance_offset=conformance_offset, conformance_limit=conformance_limit
        )

    @router.get("/api/models/{model_id}/versions/{number}/spec-bundle.zip", response_class=Response, responses=errors)
    def download_spec_bundle_zip(model_id: str, number: int):
        bundle, payload = bundles.build_zip(model_id, number)
        filename = f"spec-bundle-{bundle.model_ref['model_id']}-v{number}.zip"
        return Response(
            content=payload,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Spec-Bundle-Hash": bundle.bundle_hash,
                "X-Conformance-Sha256": bundle.conformance_sha256,
            },
        )

    @router.get("/api/conformance-runs/{conformance_run_id}", responses=errors)
    def get_conformance_run(conformance_run_id: str):
        return conformance.get_run(conformance_run_id)

    router.bundles = bundles
    router.conformance = conformance
    return router
