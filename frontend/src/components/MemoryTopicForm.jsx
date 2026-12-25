import { useState } from 'react'
import { Plus, Check, X } from 'lucide-react'

const INPUT = 'w-full px-3 py-2 bg-gray-800 text-gray-50 rounded-lg border border-gray-600 focus:outline-none focus:ring-2 focus:ring-blue-500 text-sm'

/** Small form that adds a topic memories can be filed under. */
const MemoryTopicForm = ({ onCreate }) => {
  const [open, setOpen] = useState(false)
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [justification, setJustification] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)

  const close = () => { setOpen(false); setErr(null) }

  const submit = async () => {
    setBusy(true)
    setErr(null)
    try {
      await onCreate({ name: name.trim(), description: description.trim(), justification: justification.trim() })
      setName(''); setDescription(''); setJustification('')
      setOpen(false)
    } catch (e) {
      if (e.name !== 'AbortError') setErr(e.message)
    } finally {
      setBusy(false)
    }
  }

  if (!open) {
    return (
      <button type="button" onClick={() => setOpen(true)} className="flex items-center gap-1 px-3 py-2 rounded-lg bg-gray-600 hover:bg-gray-500 text-gray-200 text-sm transition-colors">
        <Plus className="w-4 h-4" /> New topic
      </button>
    )
  }
  const ready = name.trim() && description.trim().length >= 10 && justification.trim().length >= 20
  return (
    <section aria-label="New topic" className="bg-gray-700 rounded-lg p-4 space-y-3 border border-gray-600">
      <h3 className="text-sm font-medium text-gray-200">New topic</h3>
      <label className="block text-xs text-gray-300">
        Name (lowercase words joined by hyphens)
        <input value={name} onChange={(e) => setName(e.target.value)} className={`${INPUT} mt-1`} />
      </label>
      <label className="block text-xs text-gray-300">
        Description (10 to 300 characters)
        <input value={description} onChange={(e) => setDescription(e.target.value)} maxLength={300} className={`${INPUT} mt-1`} />
      </label>
      <label className="block text-xs text-gray-300">
        Why this topic is needed (at least 20 characters)
        <input value={justification} onChange={(e) => setJustification(e.target.value)} className={`${INPUT} mt-1`} />
      </label>
      {err && <p role="alert" className="text-sm text-red-300">{err}</p>}
      <div className="flex items-center justify-end gap-2">
        <button type="button" onClick={close} className="flex items-center gap-1 px-3 py-2 rounded-lg bg-gray-600 hover:bg-gray-500 text-gray-200 text-sm">
          <X className="w-4 h-4" /> Cancel
        </button>
        <button
          type="button"
          onClick={submit}
          disabled={!ready || busy}
          className={`flex items-center gap-1 px-3 py-2 rounded-lg text-sm font-medium ${ready && !busy ? 'bg-blue-600 hover:bg-blue-700 text-white' : 'bg-gray-600 text-gray-400 cursor-not-allowed'}`}
        >
          <Check className="w-4 h-4" /> Create topic
        </button>
      </div>
    </section>
  )
}

export default MemoryTopicForm
