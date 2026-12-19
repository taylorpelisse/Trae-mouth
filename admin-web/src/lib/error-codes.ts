export type OfficialErrorInfo = {
  code: string;
  name: string;
  detail: string;
};

/**
 * 上游业务错误码与 HTTP 状态码的展示说明。
 * 码表来自客户端逆向归类与云端实测，命中后同时用于账号状态和测试台归因。
 */
export const OFFICIAL_ERRORS: Record<string, OfficialErrorInfo> = {
  "400": { code: "400", name: "请求错误", detail: "请求参数或格式不合法" },
  "4001": {
    code: "4001",
    name: "参数非法 / 配置项为空",
    detail: "官方提示 Param Is Invalid / config item is empty；检查请求参数和通道版本码",
  },
  "4011": {
    code: "4011",
    name: "设备风控限流",
    detail: "官方提示 exceeded the rate limit；按设备号限流，不是账号失效；确认设备号与官方客户端环境",
  },
  "4023": {
    code: "4023",
    name: "模型不存在",
    detail: "官方提示 model is unknown / failed to select model；当前账号或通道下没有该模型",
  },
  "4031": {
    code: "4031",
    name: "模型限流",
    detail: "该账号当前模型的日额度耗尽或权益被摘除，换号可用；次日 0 点自动恢复",
  },
  "1001": { code: "1001", name: "无法验证你", detail: "身份验证失败，需要重新登录" },
  "1002": { code: "1002", name: "鉴权失败", detail: "登录态无效，需要重新登录" },
  "20403": {
    code: "20403",
    name: "设备不匹配",
    detail: "官方提示 Token device not match；登录令牌与设备不匹配",
  },
  "1005": {
    code: "1005",
    name: "模型 / 套餐不可用",
    detail: "当前账号套餐不可用或无权使用该模型",
  },
  "4008": {
    code: "4008",
    name: "积分不足",
    detail: "账号积分已用完，已自动换号；余额刷新后恢复",
  },
  "1008": {
    code: "1008",
    name: "积分不足",
    detail: "账号积分已用完，已自动换号；余额刷新后恢复",
  },
  "3003": { code: "3003", name: "模型服务不可用", detail: "上游模型服务暂不可用" },
  "9102": { code: "9102", name: "签名校验失败", detail: "请求签名校验不通过" },
  "400006": { code: "400006", name: "自定义模型连接失败", detail: "自定义模型连通性错误" },
  "400007": { code: "400007", name: "自定义模型连接失败", detail: "自定义模型连通性错误" },
  "400008": { code: "400008", name: "自定义模型连接失败", detail: "自定义模型连通性错误" },
  "995000": { code: "995000", name: "上游内部错误", detail: "上游服务内部异常" },
  "9090": { code: "9090", name: "上游繁忙", detail: "上游排队中，可换号或稍后重试" },
  "991210": { code: "991210", name: "上游繁忙", detail: "上游排队中，可换号或稍后重试" },
  "4026": {
    code: "4026",
    name: "上下文需压缩",
    detail: "上下文达到压缩阈值，需要压缩或续接后继续",
  },
  "5100010": { code: "5100010", name: "上下文不可用", detail: "V5 上下文校验失败，需要重建" },
  "5100012": {
    code: "5100012",
    name: "压缩摘要未确认",
    detail: "压缩后需继续携带 after_compaction=true",
  },
  "5100013": { code: "5100013", name: "上下文不可用", detail: "V5 上下文不可用，需要重建" },
  "9074": {
    code: "9074",
    name: "签到设备号限流",
    detail: "官方提示「参与用户太多」，稍后再试",
  },
  "9095": {
    code: "9095",
    name: "签到设备号已被占用",
    detail: "该设备号已为其他账号签到",
  },
  "429": { code: "429", name: "上游限流", detail: "请求过于频繁，账号进入冷却" },
  "500": { code: "500", name: "上游服务异常", detail: "HTTP 500" },
  "502": { code: "502", name: "上游网关异常", detail: "HTTP 502" },
  "503": { code: "503", name: "上游服务不可用", detail: "HTTP 503" },
  "504": { code: "504", name: "上游响应超时", detail: "HTTP 504" },
};

const MESSAGE_HINTS: Array<[RegExp, string]> = [
  [/exceeded the rate limit/i, "设备风控限流（code 4011）"],
  [/param is invalid|invalid parameter|invalidparameter/i, "参数非法（code 4001）"],
  [/config item is empty/i, "配置项为空（code 4001）"],
  [/model is unknown|failed to select model/i, "模型不存在（code 4023）"],
  [/model service is unavailable/i, "模型服务不可用（code 3003）"],
  [/exceeded the quota|quota exceeded|insufficient credit/i, "积分不足（code 4008）"],
  [/no refresh token/i, "缺少 refresh token，需要重新登录"],
  [/token device not match/i, "设备不匹配（code 20403）"],
  [/invalid_grant/i, "登录凭据失效，需要重新登录"],
];

/** 优先提取上游业务码，其次才取 HTTP 状态码。 */
export function extractErrorCode(message: string): string {
  const text = String(message || "").trim();
  if (!text) return "";
  const explicit =
    text.match(/\(code\s*([A-Za-z0-9_-]+)\)/i) ||
    text.match(/native(?:\s+v5)?\s+error(?:\s+code)?\s+([A-Za-z0-9_-]+)/i) ||
    text.match(/\bcode\s*[:=]\s*([A-Za-z0-9_-]+)/i);
  if (explicit?.[1]) return explicit[1].toUpperCase();
  const http =
    text.match(/\bHTTP\s*(\d{3})\b/i) ||
    text.match(/\berror\s+code[:\s]+(\d{3})\b/i);
  return http?.[1] || "";
}

export function officialErrorInfo(codeOrMessage: string): OfficialErrorInfo | null {
  const code = extractErrorCode(codeOrMessage);
  return code ? OFFICIAL_ERRORS[code] || null : null;
}

/** 根据错误文本生成中文归因；没有匹配到官方码表时返回空串。 */
export function explainError(message: string): string {
  const text = String(message || "").trim();
  if (!text) return "";
  const info = officialErrorInfo(text);
  if (info) return `${info.name}（code ${info.code}）：${info.detail}`;
  for (const [pattern, textValue] of MESSAGE_HINTS) {
    if (pattern.test(text)) return textValue;
  }
  const http = text.match(/\bHTTP\s*(\d{3})\b/i);
  if (http) {
    const codeInfo = OFFICIAL_ERRORS[http[1]];
    if (codeInfo) return `${codeInfo.name}（${http[1]}）：${codeInfo.detail}`;
  }
  return "";
}

/** 账号状态 tooltip / 详情统一使用的描述：官方说明 + 原始原因。 */
export function describeAccountReason(reason: string): string {
  const raw = String(reason || "").trim();
  if (!raw) return "";
  const official = explainError(raw);
  if (!official) return raw;
  return raw.includes(official) ? raw : `${official} · ${raw}`;
}
