"""可选对象存储，显式凭据、受限连接池和条件写入。"""

import re
from hashlib import sha256
from importlib import import_module
from typing import Any
from uuid import uuid4

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.services.files import MAX_ICON


class S3Settings(BaseSettings):
    """仅在部署明确选择 S3 时加载，禁止从浏览器传入连接参数。"""

    model_config = SettingsConfigDict(env_prefix="ANYDOOR_S3_", hide_input_in_errors=True)
    endpoint: AnyHttpUrl
    bucket: str = Field(pattern=r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
    region: str = Field(default="us-east-1", pattern=r"^[a-z0-9-]{1,64}$")
    access_key: SecretStr = Field(min_length=1)
    secret_key: SecretStr = Field(min_length=1)

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: AnyHttpUrl) -> AnyHttpUrl:
        """仅允许无用户信息和查询参数的 HTTPS 服务根地址。"""
        if (
            value.scheme != "https"
            or value.username is not None
            or value.password is not None
            or value.query is not None
            or value.fragment is not None
            or value.path not in (None, "/")
        ):
            raise ValueError("请配置 HTTPS 对象存储根地址")
        return value


class S3Storage:
    """对象键固定由摘要生成，客户端只访问应用的文件接口。"""

    def __init__(self, settings: S3Settings) -> None:
        try:
            sdk = import_module("boto3")
            config = import_module("botocore.config").Config
            errors = import_module("botocore.exceptions")
        except ImportError:
            raise RuntimeError("S3 模式缺少 boto3 或 botocore，未切换到本地存储") from None
        self._errors: tuple[type[Exception], ...] = (errors.ClientError, errors.BotoCoreError)
        self.bucket = settings.bucket
        try:
            self.client = sdk.session.Session().client(
                "s3",
                endpoint_url=str(settings.endpoint),
                region_name=settings.region,
                aws_access_key_id=settings.access_key.get_secret_value(),
                aws_secret_access_key=settings.secret_key.get_secret_value(),
                config=config(
                    signature_version="s3v4",
                    connect_timeout=3,
                    read_timeout=5,
                    max_pool_connections=4,
                    retries={"total_max_attempts": 1},
                    s3={"addressing_style": "path"},
                ),
            )
        except self._errors:
            raise RuntimeError("无法初始化 S3 客户端，请核对部署配置") from None

    def close(self) -> None:
        """释放 SDK 连接池。"""
        self.client.close()

    def _key(self, digest: str) -> str:
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("文件标识无效")
        return f"objects/{digest[:2]}/{digest}"

    def _request(self, method: str, digest: str, **kwargs: Any) -> Any:
        try:
            return getattr(self.client, method)(Bucket=self.bucket, Key=self._key(digest), **kwargs)
        except self._errors as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if code == "NoSuchKey":
                raise FileNotFoundError("文件不存在") from None
            if code == "PreconditionFailed":
                raise FileExistsError("对象已存在") from None
            raise OSError("对象存储请求失败") from None

    def read(self, digest: str, size: int) -> bytes:
        """有界读取对象并检查长度与摘要，异常也要归还连接。"""
        if not 0 < size <= MAX_ICON:
            raise ValueError("图标大小异常")
        response = self._request("get_object", digest)
        body = response["Body"]
        try:
            if response.get("ContentLength") != size:
                raise ValueError("文件大小异常")
            content: bytes = body.read(size + 1)
        except self._errors:
            raise OSError("对象读取中断") from None
        finally:
            body.close()
        if len(content) != size or sha256(content).hexdigest() != digest:
            raise ValueError("文件校验失败")
        return content

    def put(self, digest: str, content: bytes) -> bool:
        """禁止覆盖已有对象，重复内容须先核实实际字节。"""
        if not 0 < len(content) <= MAX_ICON or sha256(content).hexdigest() != digest:
            raise ValueError("图标校验失败")
        try:
            self._request(
                "put_object", digest, IfNoneMatch="*", Body=content, ContentType="image/webp"
            )
        except FileExistsError:
            self.read(digest, len(content))
            return False
        return True

    def discard_new(self, digest: str) -> None:
        """仅供单实例写锁内补偿本次新建的无引用对象。"""
        self._request("delete_object", digest)

    def delete(self, digest: str) -> bool:
        """删除已登记对象用于文件清理；不存在时视为已清理。"""
        try:
            self._request("delete_object", digest)
        except FileNotFoundError:
            return False
        return True

    def probe_write(self) -> bool:
        """写入并删除独立探针对象，验证目标可写；不触碰业务对象键。"""
        probe = f".anydoor-probe-{uuid4().hex}"
        try:
            self.client.put_object(Bucket=self.bucket, Key=probe, Body=b"AnyDoor storage probe")
            self.client.delete_object(Bucket=self.bucket, Key=probe)
        except self._errors:
            return False
        return True
