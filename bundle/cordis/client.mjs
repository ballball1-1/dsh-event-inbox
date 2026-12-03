export function inboxClient(port, token) {
  if (!Number.isInteger(port) || port < 1 || port > 65535 || !token) {
    throw new Error("Configure the local Inbox port and capability");
  }
  return async (path, body = {}, signal) => {
    const timeout = AbortSignal.timeout(20_000);
    const response = await fetch(`http://127.0.0.1:${port}${path}`, {
      method: "POST",
      redirect: "error",
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!response.ok) throw new Error(`Inbox returned ${response.status}`);
    return response.json();
  };
}
