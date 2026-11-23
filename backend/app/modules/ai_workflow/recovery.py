"""Retry interrupted group moves inside the existing product API process."""
import logging
from threading import Event, Thread

from .service import WorkflowService

log = logging.getLogger(__name__)


class WorkflowRecovery:
    def __init__(self, service: WorkflowService):
        self.service = service
        self.stop_event = Event()
        self.thread = Thread(target=self.run, name="product-ai-workflow-recovery", daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=5)

    def run(self):
        while not self.stop_event.wait(15):
            try:
                for product_id in self.service.store.pending():
                    if self.stop_event.is_set():
                        break
                    self.service.reconcile(product_id)
            except Exception:
                log.warning("AI 处理转组暂不可用，将稍后重试")
