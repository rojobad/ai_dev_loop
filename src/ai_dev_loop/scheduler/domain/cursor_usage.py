"""Optional numeric evidence within a protected SDK dispatch journal."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from ai_dev_loop.scheduler.domain.token_usage import ProviderNativeUsage

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class SdkUsageCheckpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: Literal[1] = 1
    kind: Literal["usage_checkpoint"] = "usage_checkpoint"
    binding: Digest
    offset_key: Digest
    # A rejected counter retains only the offset and dispatch binding.
    native: ProviderNativeUsage | None


class SdkUsageDiscovery(BaseModel):
    """Finished read of the unique post-baseline candidate before replay."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: Literal[1] = 1
    binding: Digest
    status: Literal["finished"] = "finished"
    native: ProviderNativeUsage | None
