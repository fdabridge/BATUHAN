'use client'

import { useState } from 'react'
import api from '@/lib/api'

type Review = {
  standard: string
  local: string[]
  suggested: Record<string, string>
  status: string
}

export function ScopeSecondCheck({ endpoint }: { endpoint: string }) {
  const [rows, setRows] = useState<Review[] | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  if (process.env.NEXT_PUBLIC_IFC_US_ANTHROPIC_ENABLED !== 'true') return null

  async function check() {
    setBusy(true)
    setError('')
    try {
      const { data } = await api.post<Review[]>(endpoint + '/scope-second-check')
      setRows(data)
    } catch (err) {
      const detail = (err as { response?: { data?: { detail?: unknown } } }).response?.data?.detail
      setError(typeof detail === 'string' ? detail : 'Check unavailable. Your calculation has not changed.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="my-3 rounded-xl border border-gray-200 bg-white p-4 text-sm" aria-live="polite">
      {!rows && <button type="button" disabled={busy} onClick={check}
        className="font-medium text-certiva-primary hover:underline disabled:opacity-50">
        {busy ? 'Checking scope…' : 'Request a second scope check'}
      </button>}
      <p className="text-xs text-gray-500">
        Compares local classification rules with a separate Claude reading of the scope.
        Advisory only. No changes to approvals, risk, audit days or prices.
      </p>
      {error && <p role="alert" className="mt-2 text-red-700">{error}</p>}
      {rows?.map(row => (
        <div key={row.standard} className="mt-3 border-t border-gray-100 pt-2">
          <strong>{row.standard} · {row.status}</strong>
          <p>Local classification: {row.local.join(', ') || 'No match'}</p>
          {Object.entries(row.suggested).map(([code, quote]) => (
            <p key={code} className="break-words">Claude: {code} · “{quote}”</p>
          ))}
        </div>
      ))}
    </div>
  )
}
