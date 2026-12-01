"""保持现有Saver协议；写入期间借用业务库租约行锁，拒绝旧Worker checkpoint。"""

from langgraph.checkpoint.base import BaseCheckpointSaver


class FencedCheckpointSaver(BaseCheckpointSaver):
    def __init__(self, delegate, write_scope):
        super().__init__(serde=delegate.serde)
        self.delegate, self.write_scope = delegate, write_scope

    async def aget_tuple(self, config):
        return await self.delegate.aget_tuple(config)

    async def alist(self, config, *, filter=None, before=None, limit=None):
        async for item in self.delegate.alist(config, filter=filter, before=before, limit=limit):
            yield item

    async def aput(self, config, checkpoint, metadata, new_versions):
        async with self.write_scope(config):
            return await self.delegate.aput(config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        async with self.write_scope(config):
            await self.delegate.aput_writes(config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id):
        # 删除checkpoint不是Worker执行动作，原权限由调用方控制。
        return await self.delegate.adelete_thread(thread_id)

    def get_next_version(self, current, channel):
        return self.delegate.get_next_version(current, channel)
