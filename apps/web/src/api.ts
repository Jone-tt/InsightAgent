import type { ResumeResponse, SseEvent } from "./types";

const API_BASE = import.meta.env.VITE_API_BASE_URL ?? "";

export async function streamChat(
  threadId: string,
  message: string,
  reviewMode: boolean,
  onEvent: (event: SseEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const response = await fetch(`${API_BASE}/api/chat/stream`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      thread_id: threadId,
      message,
      ablation: { review_mode: reviewMode },
    }),
    signal,
  });
  if (!response.ok || !response.body) {
    throw new Error(`Stream request failed: ${response.status}`);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const frames = buffer.split(/\r?\n\r?\n/);
    buffer = frames.pop() ?? "";
    for (const frame of frames) {
      const data = frame
        .split("\n")
        .filter((line) => line.startsWith("data:"))
        .map((line) => line.slice(5).trimStart())
        .join("\n");
      if (data) onEvent(JSON.parse(data) as SseEvent);
    }
  }
}

export async function cancelChat(threadId: string): Promise<{ cancelled: boolean }> {
  const response = await fetch(`${API_BASE}/api/chat/cancel`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ thread_id: threadId }),
  });
  if (!response.ok) {
    const detail = await response.text();
    throw new Error(`Cancel failed (${response.status}): ${detail}`);
  }
  return (await response.json()) as { cancelled: boolean };
}

export async function resumeChat(
  threadId: string,
  resumeToken: string,
  userDecision: Record<string, unknown>,
): Promise<ResumeResponse> {
  const response = await fetch(`${API_BASE}/api/chat/resume`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      thread_id: threadId,
      resume_token: resumeToken,
      user_decision: userDecision,
    }),
  });
  if (!response.ok) {
    const detail = await response.text();
    throw new Error(`Resume failed (${response.status}): ${detail}`);
  }
  return (await response.json()) as ResumeResponse;
}

export function artifactUrl(path: string): string {
  const normalized = path.replaceAll("\\", "/");
  const marker = "/agent_ws/";
  const index = normalized.lastIndexOf(marker);
  const relative = index >= 0 ? normalized.slice(index + marker.length) : normalized;
  return `${API_BASE}/api/artifacts/${relative
    .split("/")
    .map((part) => encodeURIComponent(part))
    .join("/")}`;
}
