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


class BackupS3Settings(BaseSettings):
    """R19 独立备份位置：缺省未启用，显式配置备份桶后 ZIP 直接写入该 S3 位置。"""

    model_config = SettingsConfigDict(env_prefix="ANYDOOR_BACKUP_S3_", hide_input_in_errors=True)
    endpoint: AnyHttpUrl | None = None
    bucket: str = ""
    region: str = Field(default="us-east-1", pattern=r"^[a-z0-9-]{1,64}$")
    access_key: SecretStr | None = None
    secret_key: SecretStr | None = None
    prefix: str = Field(default="", max_length=128)

    @field_validator("endpoint", mode="before")
    @classmethod
    def blank_endpoint(cls, value: object) -> object:
        """Compose 未配置的变量会传空字符串，统一视为未启用。"""
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("access_key", "secret_key", mode="before")
    @classmethod
    def blank_secret(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if value is None:
            return None
        return S3Settings.validate_endpoint(value)

    @field_validator("bucket")
    @classmethod
    def validate_bucket(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned and not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", cleaned):
            raise ValueError("备份 bucket 名称格式无效")
        return cleaned

    @field_validator("prefix")
    @classmethod
    def validate_prefix(cls, value: str) -> str:
        """允许空前缀或由字母数字和少量分隔符组成的相对前缀，禁止越界。"""
        cleaned = value.strip().strip("/")
        if cleaned and not re.fullmatch(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*", cleaned):
            raise ValueError("备份前缀格式无效")
        return cleaned

    def enabled(self) -> bool:
        """只有真实配置了备份桶才启用；其余字段在启用时再校验。"""
        if not self.bucket:
            return False
        if self.endpoint is None or self.access_key is None or self.secret_key is None:
            raise ValueError("请完整配置备份 S3 端点、桶与凭据")
        return True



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
                    # 部分兼容服务不支持 aws-chunked 校验尾随签名，使用标准实际摘要。
                    request_checksum_calculation="when_required",
                    response_checksum_validation="when_required",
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

    def self_check(self) -> dict[str, Any]:
        """显式探针核对桶可达、可写、可读且可清理；不暴露端点和凭据。"""
        report: dict[str, Any] = {
            "storage_type": "s3",
            "root_exists": False,
            "layout_valid": False,
            "readable": False,
            "writable": False,
            "cleanup": True,
            "free": None,
        }
        try:
            self.client.head_bucket(Bucket=self.bucket)
            report["root_exists"] = True
            report["layout_valid"] = True
        except self._errors:
            return report
        probe = f".anydoor-storage-check-{uuid4().hex}"
        expected = b"AnyDoor object storage probe"
        try:
            self.client.put_object(Bucket=self.bucket, Key=probe, Body=expected)
            report["writable"] = True
        except self._errors:
            report["cleanup"] = False
            return report
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=probe)
            body = response["Body"]
            try:
                report["readable"] = body.read(len(expected) + 1) == expected
            finally:
                body.close()
        except self._errors:
            report["readable"] = False
        try:
            self.client.delete_object(Bucket=self.bucket, Key=probe)
        except self._errors:
            report["cleanup"] = False
        return report


class S3BackupStore:
    """R19 独立备份位置：使用独立桶或前缀存放逻辑备份 ZIP，与业务存储互不影响。"""

    kind = "s3"

    def __init__(self, settings: Any, prefix: str = "") -> None:
        from app.services.s3_storage import S3Settings as BusinessSettings

        self._storage = S3Storage(
            BusinessSettings(
                endpoint=settings.endpoint,
                bucket=settings.bucket,
                region=settings.region,
                access_key=settings.access_key,
                secret_key=settings.secret_key,
            )
        )
        self.bucket = settings.bucket
        self.prefix = prefix.strip("/") or str(getattr(settings, "prefix", "")).strip("/")
        self.local_root: Any = None

    def with_local_root(self, root: Any) -> "S3BackupStore":
        """记录本地备份目录，供业务存储回迁本地时推算默认文件根目录，不参与 S3 存取。"""
        self.local_root = root
        return self

    @property
    def client(self) -> Any:
        return self._storage.client

    def close(self) -> None:
        self._storage.close()

    def _key(self, name: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", name):
            raise ValueError("备份文件名无效")
        return f"{self.prefix}/{name}" if self.prefix else name

    @staticmethod
    def _missing(exc: BaseException) -> bool:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code")
        return code in ("NoSuchKey", "404", "NotFound")

    def exists(self, name: str) -> bool:
        """仅把 404/NoSuchKey 视为对象缺失，其余服务错误必须抛出供上层保留登记。"""
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._key(name))
        except self._storage._errors as exc:
            if self._missing(exc):
                return False
            raise OSError("备份存储暂不可用") from None
        return True

    def size(self, name: str) -> int | None:
        try:
            response = self.client.head_object(Bucket=self.bucket, Key=self._key(name))
        except self._storage._errors as exc:
            if self._missing(exc) or getattr(exc, "response", {}).get("Error", {}).get("Code") in ("NoSuchBucket", "AccessDenied"):
                return None
            raise OSError("备份存储暂不可用") from None
        length = response.get("ContentLength")
        return int(length) if isinstance(length, int) and length > 0 else None

    def read_bytes(self, name: str) -> bytes:
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=self._key(name))
        except self._storage._errors as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if code in ("NoSuchKey", "404"):
                raise FileNotFoundError("备份不存在") from None
            raise OSError("备份存储读取失败") from None
        body = response["Body"]
        try:
            return bytes(body.read())
        except self._storage._errors:
            raise OSError("备份存储读取失败") from None
        finally:
            body.close()

    def write_bytes(self, name: str, content: bytes) -> None:
        try:
            self.client.put_object(
                Bucket=self.bucket, Key=self._key(name), Body=content, ContentType="application/zip"
            )
        except self._storage._errors:
            raise OSError("备份存储写入失败") from None

    def remove(self, name: str) -> None:
        try:
            self.client.delete_object(Bucket=self.bucket, Key=self._key(name))
        except self._storage._errors:
            raise OSError("备份存储删除失败") from None

    def free(self) -> int | None:
        return None

    def probe_write(self) -> bool:
        probe = f".anydoor-backup-probe-{uuid4().hex}"
        try:
            self.client.put_object(Bucket=self.bucket, Key=self._key(probe), Body=b"probe")
            self.client.delete_object(Bucket=self.bucket, Key=self._key(probe))
        except self._storage._errors:
            return False
        return True

    def hide(self, name: str, tombstone: str) -> None:
        """删除前先复制到同桶墓碑键，提交失败时可原样恢复。"""
        try:
            self.client.copy_object(
                Bucket=self.bucket,
                Key=self._key(tombstone),
                CopySource={"Bucket": self.bucket, "Key": self._key(name)},
            )
            self.client.delete_object(Bucket=self.bucket, Key=self._key(name))
        except self._storage._errors as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if code in ("NoSuchKey", "404", "NoSuchBucket"):
                return
            raise OSError("备份存储暂不可移走") from None

    def unhide(self, tombstone: str, name: str) -> None:
        try:
            self.client.copy_object(
                Bucket=self.bucket,
                Key=self._key(name),
                CopySource={"Bucket": self.bucket, "Key": self._key(tombstone)},
            )
            self.client.delete_object(Bucket=self.bucket, Key=self._key(tombstone))
        except self._storage._errors:
            raise OSError("备份存储恢复失败") from None

    def discard_hidden(self, tombstone: str) -> None:
        try:
            self.client.delete_object(Bucket=self.bucket, Key=self._key(tombstone))
        except self._storage._errors:
            raise OSError("备份存储清理失败") from None
