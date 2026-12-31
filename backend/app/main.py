import os
from contextlib import asynccontextmanager
import logging
from fastapi import FastAPI

from app.core.exceptions.handlers import install_exception_handlers
from app.core.health import router as health_router
from app.core.logging.request import RequestLoggingMiddleware
from app.modules.central.api import router as central_router
from app.modules.category_lookup.api import router as category_lookup_router
from app.modules.products.api import router as products_router
from app.modules.products.rpa_api import router as rpa_router
from app.modules.product_images.api import router as product_images_router
from app.modules.prechecks.api import router as precheck_router
from app.modules.prechecks.listing_readiness_api import router as listing_readiness_router
from app.modules.prechecks.sku_rules_api import router as sku_rules_router
from app.modules.prechecks.worker_delivery import router as worker_precheck_results_router
from app.modules.prechecks.direct_api import router as direct_precheck_worker_router
from app.modules.prechecks.direct_api import workstation_router as direct_precheck_workstation_router
from app.modules.access_tokens.api import router as access_tokens_router
from app.modules.ai_workflow.api import router as ai_workflow_router
from app.modules.listing_closure.api import router as listing_closure_router

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.core.config import get_settings
    settings = get_settings()
    runner = None
    workflow_recovery = None
    workflow_reporting = None
    workflow_ledger = None
    workflow_snapshot = None
    listing_consumer = None
    if settings.reporting_enabled is None:
        log.warning("商品处理汇总开关配置无效，汇总暂未启用")
    if settings.reporting_group_snapshot_enabled is None:
        log.warning("商品分组快照开关配置无效，快照暂未启用")
    if settings.auto_precheck_enabled:
        from app.core.database.session import get_database_engine
        from app.modules.prechecks.runner import PrecheckRunner
        runner = PrecheckRunner(get_database_engine(), settings)
        runner.start()
    if settings.enable_group_writes and settings.configured_ai_workflow() and settings.database_url:
        from app.core.database.session import get_database_engine
        from app.modules.ai_workflow.recovery import WorkflowRecovery
        from app.modules.ai_workflow.service import WorkflowService
        from app.modules.ai_workflow.store import WorkflowStore
        workflow_recovery = WorkflowRecovery(WorkflowService(get_database_engine(), WorkflowStore(
            settings.configured_ai_workflow(), reporting_enabled=settings.reporting_enabled)))
        workflow_recovery.start()
    if settings.ai_ledger_token_file and settings.configured_ai_workflow():
        from app.modules.ai_workflow.ledger import LedgerDispatcher
        from app.modules.ai_workflow.store import WorkflowStore
        workflow_ledger = LedgerDispatcher(WorkflowStore(settings.configured_ai_workflow(),
                                            ledger_source=settings.listing_ledger_source), settings)
        workflow_ledger.start()
    if settings.reporting_enabled and settings.configured_ai_workflow():
        from app.modules.ai_workflow.reporting import ReportingDispatcher
        from app.modules.ai_workflow.store import WorkflowStore
        workflow_reporting = ReportingDispatcher(WorkflowStore(settings.configured_ai_workflow(), reporting_enabled=True), settings)
        workflow_reporting.start()
        if settings.reporting_group_snapshot_enabled and settings.database_url:
            from app.core.database.session import get_database_engine
            from app.modules.ai_workflow.group_snapshot import SnapshotCoordinator
            workflow_snapshot = SnapshotCoordinator(get_database_engine(), workflow_reporting.outbox.store,
                                                    workflow_reporting.client, workflow_reporting.snapshot_ready)
            workflow_snapshot.start()
    if settings.listing_closure_enabled and settings.configured_listing_closure() and settings.database_url:
        from app.core.database.session import get_database_engine
        from app.modules.listing_closure.consumer import ClosureConsumer
        from app.modules.listing_closure.service import ClosureService
        from app.modules.listing_closure.store import ClosureStore
        listing_consumer = ClosureConsumer(ClosureService(get_database_engine(), ClosureStore(
            settings.configured_listing_closure()), settings.listing_closure_library_base_url, categories_only=bool(settings.ai_ledger_token_file)), settings)
        listing_consumer.log_agent = getattr(app.state, "log_agent", None)
        listing_consumer.start()
        app.state.listing_consumer = listing_consumer
    try:
        yield
    finally:
        if runner:
            runner.stop()
        if workflow_recovery:
            workflow_recovery.stop()
        if workflow_snapshot:
            workflow_snapshot.stop()
        if workflow_ledger:
            workflow_ledger.stop()
        if workflow_reporting:
            workflow_reporting.stop()
        if listing_consumer:
            listing_consumer.stop()


def create_application() -> FastAPI:
    app = FastAPI(title="商品云库", version="0.1.0", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(RequestLoggingMiddleware)
    if os.getenv("SIYU_LOG_ENABLED") == "1":
        try:
            from app.siyu_log_agent import install
            install(app, "product-library")
        except Exception:
            logging.getLogger(__name__).error("Shared server log module unavailable")

    install_exception_handlers(app)
    app.include_router(health_router)
    app.include_router(central_router)
    app.include_router(category_lookup_router)
    app.include_router(products_router)
    app.include_router(rpa_router)
    app.include_router(product_images_router)
    app.include_router(precheck_router)
    app.include_router(listing_readiness_router)
    app.include_router(sku_rules_router)
    app.include_router(worker_precheck_results_router)
    app.include_router(direct_precheck_worker_router)
    app.include_router(direct_precheck_workstation_router)
    app.include_router(access_tokens_router)
    app.include_router(ai_workflow_router)
    app.include_router(listing_closure_router)
    # 现有库的 schema_migrations 由手机采集项目唯一管理，本服务不执行 DDL。
    return app


app = create_application()
