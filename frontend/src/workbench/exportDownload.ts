import { apiBlob } from './api.ts'

export type ExportFormat = 'markdown' | 'sarif'

export function sanitizeDownloadSegment(taskId: string): string {
  return taskId.replace(/[^A-Za-z0-9_-]/g, '_')
}

export function buildExportFilename(taskId: string, format: ExportFormat): string {
  const safeId = sanitizeDownloadSegment(taskId)
  return format === 'markdown' ? `amc-review-${safeId}.md` : `amc-${safeId}.sarif.json`
}

export function triggerBlobDownload(blob: Blob, filename: string): void {
  const blobUrl = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = blobUrl
  anchor.download = filename
  document.body.append(anchor)
  anchor.click()
  anchor.remove()
  window.setTimeout(() => URL.revokeObjectURL(blobUrl), 1000)
}

export async function downloadTaskExport(taskId: string, format: ExportFormat): Promise<void> {
  const blob = await apiBlob(`/api/tasks/${encodeURIComponent(taskId)}/export/${format}?download=1`)
  triggerBlobDownload(blob, buildExportFilename(taskId, format))
}

export async function copyTextToClipboard(text: string): Promise<boolean> {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      // Fallback below.
    }
  }
  try {
    const el = document.createElement('textarea')
    el.value = text
    el.style.position = 'fixed'
    el.style.opacity = '0'
    document.body.appendChild(el)
    el.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(el)
    return ok
  } catch {
    return false
  }
}
