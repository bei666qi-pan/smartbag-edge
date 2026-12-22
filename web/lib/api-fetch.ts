// 客户端统一 fetch 包装：会话过期(401)时自动跳登录页。
let redirecting = false

export async function apiFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const res = await fetch(input, init)
  if (res.status === 401 && typeof window !== "undefined" && !redirecting) {
    redirecting = true
    window.location.replace(new URL("/login", window.location.origin))
  }
  return res
}
