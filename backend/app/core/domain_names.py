"""业务申请中的站点主域名规范化，不用于 DNS 记录名称或目标值。"""


def normalize_request_domain(domain: str) -> str:
    """兼容用 www 地址填写主域名；保留 api 等其他子域名前缀。"""
    domain = domain.strip().lower().rstrip(".")
    if domain.startswith("www."):
        domain = domain[4:]
    return domain
