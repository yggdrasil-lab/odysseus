import React, { useState } from 'react'
import { ChevronDown, ChevronRight, Mail } from 'lucide-react'

import type { MergedEmailRecord, RawEmailPayload } from '../types'

export interface SourceEmailDisclosureProps {
  payload: RawEmailPayload | Record<string, unknown> | null | undefined
}

interface ParsedSourceEmail {
  subject: string | null
  sender: string | null
  receivedAt: string | null
  matchReason: string | null
  bodyText: string | null
  mergedEmails: MergedEmailRecord[]
}

function readMetaString(
  payload: Record<string, unknown> | null | undefined,
  key: string,
): string | null {
  const val = payload?.[key]
  return typeof val === 'string' && val.trim() ? val.trim() : null
}

function readMergedEmails(
  payload: Record<string, unknown> | null | undefined,
): MergedEmailRecord[] {
  const raw = payload?.merged_emails
  if (!Array.isArray(raw)) return []
  return raw.filter((item): item is MergedEmailRecord => Boolean(item && typeof item === 'object'))
}

function parseSourceEmail(payload: Record<string, unknown>): ParsedSourceEmail {
  const rawReason = readMetaString(payload, 'matched_trip_reason')
  return {
    subject: readMetaString(payload, 'subject'),
    sender: readMetaString(payload, 'from_address'),
    receivedAt: readMetaString(payload, 'received_at'),
    matchReason: rawReason ? rawReason.replace(/_/g, ' ') : null,
    bodyText: readMetaString(payload, 'body_text') ?? readMetaString(payload, 'excerpt'),
    mergedEmails: readMergedEmails(payload),
  }
}

const MergedEmailRow: React.FC<{ entry: MergedEmailRecord; index: number }> = ({ entry, index }) => {
  const rec = entry as Record<string, unknown>
  const subject = readMetaString(rec, 'subject')
  const sender = readMetaString(rec, 'from_address')
  const receivedAt = readMetaString(rec, 'received_at')
  const rawMatchedBy = readMetaString(rec, 'matched_by')
  const matchedBy = rawMatchedBy ? rawMatchedBy.replace(/_/g, ' ') : null
  const bodyText = readMetaString(rec, 'body_text')
  return (
    <div className="rounded-lg bg-background/60 border border-border/60 p-2 space-y-1 text-[11px]">
      <div className="flex flex-wrap items-center justify-between gap-1.5 text-foreground font-medium">
        <span>{subject ?? `Merged email #${index + 1}`}</span>
        {Boolean(matchedBy) && (
          <span className="px-1.5 py-0.5 rounded bg-card border border-border font-mono text-[10px] text-accent">
            {matchedBy}
          </span>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-muted">
        {Boolean(sender) && <span>From: {sender}</span>}
        {Boolean(receivedAt) && <span>Received: {receivedAt}</span>}
      </div>
      {Boolean(bodyText) && (
        <pre className="max-h-36 overflow-y-auto whitespace-pre-wrap break-words rounded bg-card/60 border border-border/50 p-2 font-mono text-[11px] text-slate-300 leading-relaxed">
          {bodyText}
        </pre>
      )}
    </div>
  )
}

const SourceEmailMetaList: React.FC<{ info: ParsedSourceEmail }> = ({ info }) => (
  <dl className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-1 text-[11px]">
    {Boolean(info.subject) && (
      <div><dt className="inline font-semibold text-muted">Subject: </dt><dd className="inline text-foreground break-words">{info.subject}</dd></div>
    )}
    {Boolean(info.sender) && (
      <div><dt className="inline font-semibold text-muted">From: </dt><dd className="inline text-foreground break-words">{info.sender}</dd></div>
    )}
    {Boolean(info.receivedAt) && (
      <div><dt className="inline font-semibold text-muted">Received: </dt><dd className="inline font-mono text-foreground">{info.receivedAt}</dd></div>
    )}
    {Boolean(info.matchReason) && (
      <div><dt className="inline font-semibold text-muted">Match: </dt><dd className="inline font-mono text-accent">{info.matchReason}</dd></div>
    )}
  </dl>
)

const SourceEmailPanel: React.FC<{ info: ParsedSourceEmail }> = ({ info }) => (
  <div
    data-testid="source-email-panel"
    className="mt-2 rounded-lg bg-card/70 border border-border/70 p-3 space-y-2 text-xs"
  >
    <SourceEmailMetaList info={info} />
    {Boolean(info.bodyText) && (
      <pre
        data-testid="source-email-body"
        className="max-h-60 overflow-y-auto whitespace-pre-wrap break-words rounded-lg bg-background/80 border border-border/70 p-2.5 font-mono text-[11px] text-slate-200 leading-relaxed"
      >
        {info.bodyText}
      </pre>
    )}
    {info.mergedEmails.length > 0 && (
      <div className="space-y-1.5 pt-1 border-t border-border/50">
        <p className="text-[11px] font-semibold text-muted">Merged Emails ({info.mergedEmails.length})</p>
        {info.mergedEmails.map((entry, idx) => (
          <MergedEmailRow key={`${entry.message_id ?? 'merged'}-${idx}`} entry={entry} index={idx} />
        ))}
      </div>
    )}
  </div>
)

export const SourceEmailDisclosure: React.FC<SourceEmailDisclosureProps> = ({ payload }) => {
  const [expanded, setExpanded] = useState(false)
  if (!payload) return null
  const info = parseSourceEmail(payload as Record<string, unknown>)
  const hasContent =
    Boolean(info.subject || info.sender || info.receivedAt || info.matchReason || info.bodyText) ||
    info.mergedEmails.length > 0
  if (!hasContent) return null

  return (
    <div className="pt-1 border-t border-border/50">
      <button
        type="button"
        aria-expanded={expanded}
        data-testid="source-email-toggle"
        onClick={() => setExpanded((prev) => !prev)}
        className="inline-flex items-center gap-1.5 min-h-[44px] sm:min-h-[34px] px-2.5 py-1 rounded-lg text-xs font-medium text-muted hover:text-foreground hover:bg-card/80 transition-colors"
      >
        {expanded ? <ChevronDown className="w-3.5 h-3.5 shrink-0" /> : <ChevronRight className="w-3.5 h-3.5 shrink-0" />}
        <Mail className="w-3.5 h-3.5 text-accent shrink-0" />
        <span>Source Email</span>
        {info.mergedEmails.length > 0 && (
          <span className="px-1.5 py-0.5 rounded bg-card border border-border font-mono text-[10px] text-accent">
            +{info.mergedEmails.length} merged
          </span>
        )}
      </button>
      {expanded && <SourceEmailPanel info={info} />}
    </div>
  )
}
