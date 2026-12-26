import asyncio
from uuid import NAMESPACE_URL, uuid5

from ..agent.errors import AgentError
from ..services import ServiceError
from .dto import ImageAnalysis, ImageRef, ImageRequirement
from .ingest import ImageLimits, crop_image, ingest_image
from .provider import ImageProvider
from .storage import ImageStore


class ImageService:
    def __init__(self, store, limits=None, provider=None):
        self.store = ImageStore(store)
        self.limits = limits or ImageLimits()
        self.provider = provider or ImageProvider()
        self.slots = asyncio.Semaphore(self.limits.parallel)

    def upload(self, session_id, filename, data, content_type, key):
        metadata, pixels = ingest_image(filename, data, content_type, self.limits)
        return self.store.create(session_id, metadata, pixels, key)

    async def analyze(self, session_id, source_id, body, key):
        source, pixels = await asyncio.to_thread(self.store.get, session_id, source_id)
        png = await asyncio.to_thread(crop_image, pixels, body.region, source.width, source.height)
        provider = self.provider.name()
        aid = None
        try:
            aid, saved = self.store.reserve(source_id, {**body.model_dump(mode="json"), "provider": provider}, key)
            if saved is not None:
                return ImageAnalysis.model_validate(saved)
            async with self.slots:
                draft = await asyncio.wait_for(self.provider.analyze(png), self.limits.analysis_timeout)
            ref = ImageRef(source_id=source_id, sha256=source.sha256, canonical_sha256=source.canonical_sha256,
                           region=body.region, scope="selected_region" if body.region else "whole_image")
            requirements = [ImageRequirement(**item.model_dump(), source_refs=[ref],
                id="imgreq_" + uuid5(NAMESPACE_URL, f"{aid}:{i}:{item.text}").hex)
                for i, item in enumerate(draft.requirements)]
            result = ImageAnalysis(id=aid, source_id=source_id, provider=provider, description=draft.description,
                                   requirements=requirements, uncertainties=draft.uncertainties, source_refs=[ref])
            self.store.finish(aid, result.model_dump(mode="json"))
            return result
        except (AgentError, asyncio.TimeoutError, TimeoutError) as error:
            code = error.code if isinstance(error, AgentError) else "PROVIDER_TIMEOUT"
            if aid is not None:
                self.store.finish(aid, code=code)
            raise ServiceError(503, code, "Не удалось выполнить разбор изображения") from error
        except BaseException:
            if aid is not None:
                self.store.finish(aid, code="IMAGE_ANALYSIS_INTERRUPTED")
            raise
