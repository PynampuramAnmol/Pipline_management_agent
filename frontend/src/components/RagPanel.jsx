import { useEffect, useState } from 'react'
import { Card } from './common.jsx'

async function post(url, body) {
  let res
  try {
    res = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  } catch { throw new Error('Diagnosis needs the Python API. Start it with: python server.py') }
  const json = res.headers.get('content-type')?.includes('application/json')
  if (!json) throw new Error('Diagnosis needs the Python API. Start it with: python server.py')
  const data = await res.json()
  if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `Request failed (${res.status})`)
  return data
}

export default function RagPanel({ run }) {
  const [result, setResult] = useState(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState('')
  const body = { run_id: run.run_id, job_id: run.job_id, job_name: run.job_name, error_message: run.error_message || '' }

  async function work(fn) {
    setBusy(true); setError('')
    try { await fn() } catch (err) { setError(err.message) } finally { setBusy(false) }
  }
  const analyze = explain => work(async () => setResult(await post('/api/rag/analyze', { ...body, explain })))
  const save = event => {
    event.preventDefault()
    work(async () => {
      await post('/api/rag/resolve', { ...body, note })
      setNote('')
      setResult(await post('/api/rag/analyze', body))
    })
  }
  useEffect(() => { analyze(false) }, [])

  return <Card title="RAG diagnosis" id="rag-diagnosis"><div className="connection-form">
    {busy && <p className="muted" role="status">Working… the first search loads the model.</p>}
    {error && <p className="inline-error" role="alert">{error}</p>}
    {result?.status === 'no_error_text' && <p className="muted">{result.note}</p>}
    {result?.status === 'ok' && <>
      {result.lexical_fallback && <p className="demo-notice">Embedding model unavailable. Using word-overlap matching, which is less accurate.</p>}
      <p>Category: <strong>{result.category?.value || 'no confident match'}</strong>{result.category && ` (from ${result.category.doc_id}, score ${result.category.score})`}</p>
      {result.saved_fix && <><h3>Your saved fix</h3><p>{result.saved_fix.note}</p></>}
      {result.resolutions.length > 0 && <><h3>Similar failures fixed before</h3><ul>{result.resolutions.map(r => <li key={r.doc_id}>{r.note} <span className="muted">({r.job_name}, run {r.run_id}, score {r.score})</span></li>)}</ul></>}
      <h3>Suggested checks</h3>
      {result.checks.length ? <ul>{result.checks.map(c => <li key={c.text}>{c.text} <span className="muted">({c.doc_id})</span></li>)}</ul> : <p className="muted">{result.checks_note}</p>}
      <h3>Similar documents</h3>
      {result.references.length ? <ul>{result.references.map(r => <li key={r.chunk_id}><strong>{r.doc_id} · {r.title}</strong> <span className="muted">score {r.score}, {r.source} data</span><br />{r.snippet}</li>)}</ul> : <p className="muted">Nothing similar in the knowledge base.</p>}
      {result.explanation && <><h3>Local LLM explanation</h3>{result.explanation.text && <pre className="connection-error">{result.explanation.text}</pre>}<p className="muted">{result.explanation.note}</p></>}
      <p className="muted">{result.note}</p>
      <div className="connection-actions"><button type="button" className="btn btn-secondary" disabled={busy} onClick={() => analyze(true)}>Explain with local LLM</button></div>
      <form onSubmit={save} className="connection-form">
        <label className="field">How was it fixed?<input value={note} onChange={e => setNote(e.target.value)} maxLength={2000} required placeholder="e.g. Renamed order_total to order_amount" /></label>
        <div className="connection-actions"><button className="btn btn-primary" disabled={busy}>Save fix to knowledge base</button></div>
      </form>
    </>}
  </div></Card>
}
