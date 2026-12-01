"""只读页面验收区分预期权限拒绝、取消查询与真实请求失败。"""


def response_kind(role, status):
    if status < 400:
        return "success"
    # 这两种测试身份仅获部分业务权限；拒绝页面仅验证安全降级，不算可用功能。
    if status == 403 and role in {"reviewer", "governor"}:
        return "expected_access_denial"
    return "http_error"


def request_failure_kind(method, failure):
    # Vue切页会中止未完成的GET；其他网络错误不能伪装为空数据。
    if method == "GET" and failure == "net::ERR_ABORTED":
        return "cancelled_read"
    return "request_error"
