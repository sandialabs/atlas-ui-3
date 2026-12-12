/**
 * Tests for the elicitation schema and queue utilities: turning an MCP
 * `requestedSchema` into form fields, building the answer, and holding
 * several pending requests.
 */

import { describe, it, expect } from 'vitest'
import {
  buildResponseData,
  fieldLabel,
  initialFormData,
  isFieldValid,
  isFormValid,
  parseResponseSchema,
  safeElicitationUrl,
} from '../utils/elicitationSchema'
import {
  MAX_QUEUED_ELICITATIONS,
  enqueueElicitation,
  reconcileElicitations,
  scopeElicitations,
  settleElicitation,
  unplacedElicitations,
} from '../utils/elicitationQueue'

const schemaOf = (properties, required = []) => ({ type: 'object', properties, required })

describe('parseResponseSchema', () => {
  it('treats an empty schema as confirmation only', () => {
    expect(parseResponseSchema({ type: 'object', properties: {} })).toEqual([
      { name: 'none', type: 'none', required: false },
    ])
    expect(parseResponseSchema(null)).toEqual([])
  })

  it('reads a plain enum as a single choice', () => {
    const [field] = parseResponseSchema(schemaOf({ value: { type: 'string', enum: ['red', 'blue'] } }, ['value']))
    expect(field.type).toBe('enum')
    expect(field.required).toBe(true)
    expect(field.options).toEqual([
      { value: 'red', label: 'red' },
      { value: 'blue', label: 'blue' },
    ])
  })

  it('reads titled choices from oneOf, anyOf and enumNames', () => {
    const fields = parseResponseSchema(schemaOf({
      size: { type: 'string', oneOf: [{ const: 's', title: 'Small' }, { const: 'l', title: 'Large' }] },
      tier: { type: 'string', anyOf: [{ const: 'a', title: 'Alpha' }] },
      old: { type: 'string', enum: ['x', 'y'], enumNames: ['Ex', 'Why'] },
    }))
    expect(fields.map(f => f.type)).toEqual(['enum', 'enum', 'enum'])
    expect(fields[0].options).toEqual([{ value: 's', label: 'Small' }, { value: 'l', label: 'Large' }])
    expect(fields[1].options).toEqual([{ value: 'a', label: 'Alpha' }])
    expect(fields[2].options).toEqual([{ value: 'x', label: 'Ex' }, { value: 'y', label: 'Why' }])
  })

  it('reads an array of choices as a multi-select', () => {
    const [plain, titled] = parseResponseSchema(schemaOf({
      toppings: { type: 'array', items: { type: 'string', enum: ['a', 'b'] }, minItems: 1, maxItems: 2 },
      extras: { type: 'array', items: { anyOf: [{ const: 'x', title: 'Extra X' }] } },
    }))
    expect(plain.type).toBe('multiselect')
    expect(plain.options.map(o => o.value)).toEqual(['a', 'b'])
    expect(plain.minItems).toBe(1)
    expect(plain.maxItems).toBe(2)
    expect(titled.options).toEqual([{ value: 'x', label: 'Extra X' }])
  })

  it('carries titles, formats and limits', () => {
    const [age, email] = parseResponseSchema(schemaOf({
      age: { type: 'integer', title: 'Your age', minimum: 0, maximum: 120 },
      email: { type: 'string', format: 'email', maxLength: 50 },
    }))
    expect(fieldLabel(age)).toBe('Your age')
    expect(age.minimum).toBe(0)
    expect(age.maximum).toBe(120)
    expect(email.format).toBe('email')
    expect(fieldLabel(email)).toBe('Email')
    expect(fieldLabel({ name: 'due_date' })).toBe('Due Date')
  })
})

describe('form validity', () => {
  const fields = parseResponseSchema(schemaOf({
    name: { type: 'string', minLength: 2 },
    count: { type: 'integer', minimum: 1, maximum: 5 },
    note: { type: 'string' },
    picks: { type: 'array', items: { type: 'string', enum: ['a', 'b', 'c'] }, minItems: 1, maxItems: 2 },
  }, ['name', 'count', 'picks']))
  const [name, count, note, picks] = fields

  it('requires required fields and leaves optional ones free', () => {
    expect(isFieldValid(name, '')).toBe(false)
    expect(isFieldValid(name, 'A')).toBe(false)
    expect(isFieldValid(name, 'Al')).toBe(true)
    expect(isFieldValid(note, '')).toBe(true)
  })

  it('holds numbers to their type and range', () => {
    expect(isFieldValid(count, '')).toBe(false)
    expect(isFieldValid(count, 2.5)).toBe(false)
    expect(isFieldValid(count, 0)).toBe(false)
    expect(isFieldValid(count, 6)).toBe(false)
    expect(isFieldValid(count, 3)).toBe(true)
  })

  it('holds multi-selects to their size', () => {
    expect(isFieldValid(picks, [])).toBe(false)
    expect(isFieldValid(picks, ['a'])).toBe(true)
    expect(isFieldValid(picks, ['a', 'b', 'c'])).toBe(false)
  })

  it('takes the minimum selection count from minItems, not from required', () => {
    const [open, capped, optional] = parseResponseSchema(schemaOf({
      open: { type: 'array', items: { enum: ['a', 'b'] } },
      capped: { type: 'array', items: { enum: ['a', 'b'] }, maxItems: 0 },
      optional: { type: 'array', items: { enum: ['a', 'b', 'c'] }, minItems: 2 },
    }, ['open', 'capped']))
    expect(isFieldValid(open, [])).toBe(true)
    expect(isFieldValid(capped, [])).toBe(true)
    expect(isFieldValid(capped, ['a'])).toBe(false)
    // Optional: none is fine (the field is omitted), a partial answer is not.
    expect(isFieldValid(optional, [])).toBe(true)
    expect(isFieldValid(optional, ['a'])).toBe(false)
    expect(isFieldValid(optional, ['a', 'b'])).toBe(true)
  })

  it('accepts a form only when every field is valid', () => {
    const start = initialFormData(fields)
    expect(start).toEqual({ name: '', count: '', note: '', picks: [] })
    expect(isFormValid(fields, start)).toBe(false)
    expect(isFormValid(fields, { name: 'Al', count: 3, note: '', picks: ['a'] })).toBe(true)
  })
})

describe('buildResponseData', () => {
  it('answers null for a confirmation-only request', () => {
    const fields = parseResponseSchema({ type: 'object', properties: {} })
    expect(buildResponseData(fields, {})).toBeNull()
  })

  it('answers the bare value for a single value field', () => {
    const fields = parseResponseSchema(schemaOf({ value: { type: 'array', items: { enum: ['a', 'b'] } } }))
    expect(buildResponseData(fields, { value: ['b'] })).toEqual(['b'])
  })

  it('omits optional fields that were left blank', () => {
    const fields = parseResponseSchema(schemaOf({
      title: { type: 'string' },
      nickname: { type: 'string' },
      age: { type: 'integer' },
      subscribed: { type: 'boolean' },
    }, ['title']))
    const data = buildResponseData(fields, { title: 'Dr', nickname: '', age: '', subscribed: false })
    expect(data).toEqual({ title: 'Dr', subscribed: false })
  })

  it('answers an empty object for an optional single value left blank', () => {
    const number = parseResponseSchema(schemaOf({ value: { type: 'number' } }))
    expect(isFormValid(number, initialFormData(number))).toBe(true)
    expect(buildResponseData(number, initialFormData(number))).toEqual({})

    const choice = parseResponseSchema(schemaOf({ value: { type: 'string', enum: ['a', 'b'] } }))
    expect(buildResponseData(choice, initialFormData(choice))).toEqual({})

    // Answered, or required, still sends the bare value.
    expect(buildResponseData(number, { value: 4 })).toBe(4)
    const required = parseResponseSchema(schemaOf({ value: { type: 'string' } }, ['value']))
    expect(buildResponseData(required, { value: 'x' })).toBe('x')
  })

  it('omits an unanswered optional list the schema would reject', () => {
    const fields = parseResponseSchema(schemaOf({
      title: { type: 'string' },
      extras: { type: 'array', items: { enum: ['a', 'b'] }, minItems: 1 },
      tags: { type: 'array', items: { enum: ['a', 'b'] } },
    }, ['title']))
    const formData = { title: 'Dr', extras: [], tags: [] }
    expect(isFormValid(fields, formData)).toBe(true)
    expect(buildResponseData(fields, formData)).toEqual({ title: 'Dr', tags: [] })
  })

  it('sends a date-time as an instant', () => {
    const fields = parseResponseSchema(schemaOf({ when: { type: 'string', format: 'date-time' } }, ['when']))
    const data = buildResponseData(fields, { when: '2027-01-15T09:30' })
    expect(data.when).toBe(new Date('2027-01-15T09:30').toISOString())
  })
})

describe('safeElicitationUrl', () => {
  it('passes web addresses', () => {
    expect(safeElicitationUrl('https://auth.example.com/start?x=1')).toBe('https://auth.example.com/start?x=1')
    expect(safeElicitationUrl('http://localhost:8080/cb')).toBe('http://localhost:8080/cb')
  })

  it('refuses everything else', () => {
    for (const url of ['javascript:alert(1)', 'data:text/html,x', 'file:///etc/passwd', '/relative', '', null, undefined]) {
      expect(safeElicitationUrl(url)).toBeNull()
    }
  })
})

describe('elicitation queue', () => {
  const a = { elicitation_id: 'a' }
  const b = { elicitation_id: 'b' }

  it('keeps requests in arrival order instead of replacing the one on screen', () => {
    const queue = enqueueElicitation(enqueueElicitation([], a), b)
    expect(queue).toEqual([a, b])
  })

  it('ignores a request that is already queued or has no id', () => {
    const queue = [a]
    expect(enqueueElicitation(queue, { elicitation_id: 'a' })).toBe(queue)
    expect(enqueueElicitation(queue, {})).toBe(queue)
    expect(enqueueElicitation(queue, null)).toBe(queue)
  })

  it('settles one request and leaves the rest', () => {
    expect(settleElicitation([a, b], 'a')).toEqual([b])
    expect(settleElicitation([a, b], 'b')).toEqual([a])
  })

  it('returns the same queue when nothing matched', () => {
    const queue = [a]
    expect(settleElicitation(queue, 'zzz')).toBe(queue)
    expect(settleElicitation(queue, undefined)).toBe(queue)
    expect(settleElicitation(null, 'a')).toEqual([])
  })
})

describe('reconcileElicitations', () => {
  const asked = { elicitation_id: 'a', run_id: 'r1', execution_revision: 4 }
  const later = { elicitation_id: 'b', run_id: 'r1', execution_revision: 9 }
  const snapshot = pending => ({ run_id: 'r1', revision: 6, pending_requests: pending })

  it('drops a question the run no longer holds (answered in another tab)', () => {
    expect(reconcileElicitations([asked], snapshot([]))).toEqual([])
  })

  it('keeps a question the run is still waiting on', () => {
    const queue = [asked]
    expect(reconcileElicitations(queue, snapshot([{ type: 'elicitation_request', elicitation_id: 'a' }]))).toBe(queue)
  })

  it('keeps a question asked after the snapshot was taken', () => {
    const queue = [later]
    expect(reconcileElicitations(queue, snapshot([]))).toBe(queue)
  })

  it('keeps questions of other runs and questions it cannot place', () => {
    const queue = [
      { elicitation_id: 'c', run_id: 'r2', execution_revision: 1 },
      { elicitation_id: 'd' },
      { elicitation_id: 'e', run_id: 'r1' },
    ]
    expect(reconcileElicitations(queue, snapshot([]))).toBe(queue)
  })

  it('ignores a snapshot with no run or revision', () => {
    const queue = [asked]
    expect(reconcileElicitations(queue, null)).toBe(queue)
    expect(reconcileElicitations(queue, { run_id: 'r1', pending_requests: [] })).toBe(queue)
    expect(reconcileElicitations(queue, { revision: 6, pending_requests: [] })).toBe(queue)
  })
})

describe('string formats', () => {
  const field = format => parseResponseSchema(schemaOf({ value: { type: 'string', format } }, ['value']))[0]

  it('rejects an answer that does not match the declared format', () => {
    expect(isFieldValid(field('email'), 'not-an-email')).toBe(false)
    expect(isFieldValid(field('email'), 'ada@example.com')).toBe(true)
    expect(isFieldValid(field('uri'), 'example')).toBe(false)
    expect(isFieldValid(field('uri'), 'https://example.com/a')).toBe(true)
    expect(isFieldValid(field('date'), '2027-02-30')).toBe(false)
    expect(isFieldValid(field('date'), '15/01/2027')).toBe(false)
    expect(isFieldValid(field('date'), '2027-01-15')).toBe(true)
    expect(isFieldValid(field('date-time'), 'soon')).toBe(false)
    expect(isFieldValid(field('date-time'), '2027-01-15T09:30')).toBe(true)
  })

  it('leaves an unknown format and a blank optional field alone', () => {
    expect(isFieldValid(field('hostname'), 'anything')).toBe(true)
    const optional = parseResponseSchema(schemaOf({ value: { type: 'string', format: 'email' } }))[0]
    expect(isFieldValid(optional, '')).toBe(true)
  })

  it('keeps the milliseconds of a date-time default', () => {
    const fields = parseResponseSchema(schemaOf({
      when: { type: 'string', format: 'date-time', default: '2027-01-15T09:30:00.500Z' },
    }))
    const start = initialFormData(fields)
    expect(start.when).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.500$/)
    expect(buildResponseData(fields, start)).toEqual({ when: '2027-01-15T09:30:00.500Z' })
  })

  it('counts string lengths in code points, as JSON Schema does', () => {
    const [atLeastTwo] = parseResponseSchema(schemaOf({ value: { type: 'string', minLength: 2 } }, ['value']))
    const [atMostOne] = parseResponseSchema(schemaOf({ value: { type: 'string', maxLength: 1 } }, ['value']))
    const mathBold = '\u{1D400}' // one code point, two UTF-16 units
    expect(isFieldValid(atLeastTwo, mathBold)).toBe(false)
    expect(isFieldValid(atMostOne, mathBold)).toBe(true)
  })

  it('shows a date-time default as local time and answers with the same instant', () => {
    const fields = parseResponseSchema(schemaOf({
      when: { type: 'string', format: 'date-time', default: '2027-01-15T09:30:00Z' },
      note: { type: 'string' },
    }))
    const start = initialFormData(fields)
    // What a datetime-local input accepts: no offset, no "Z".
    expect(start.when).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/)
    expect(buildResponseData(fields, start)).toEqual({ when: '2027-01-15T09:30:00.000Z' })
  })

  it('answers an untouched date-time default in a repeated hour with the same instant', () => {
    // 2026-11-01T08:30Z is 01:30 MDT in Denver; 01:30 occurs twice that night,
    // so the wall-clock text alone names the wrong one (01:30 MST = 08:30Z+1h).
    const previous = process.env.TZ
    process.env.TZ = 'America/Denver'
    try {
      const fields = parseResponseSchema(schemaOf({
        when: { type: 'string', format: 'date-time', default: '2026-11-01T08:30:00Z' },
        note: { type: 'string' },
      }))
      const start = initialFormData(fields)
      expect(start.when).toBe('2026-11-01T01:30')
      expect(buildResponseData(fields, start)).toEqual({ when: '2026-11-01T08:30:00.000Z' })
      // An edited value is still read as local wall-clock time.
      expect(buildResponseData(fields, { ...start, when: '2026-11-01T03:00' }))
        .toEqual({ when: '2026-11-01T10:00:00.000Z' })
    } finally {
      if (previous === undefined) delete process.env.TZ
      else process.env.TZ = previous
    }
  })

  it('keeps a field named __proto__ as an ordinary answer', () => {
    const schema = JSON.parse('{"type":"object","properties":{"__proto__":{"type":"string"},"note":{"type":"string"}},"required":["__proto__"]}')
    const fields = parseResponseSchema(schema)
    const start = initialFormData(fields)
    expect(Object.prototype.hasOwnProperty.call(start, '__proto__')).toBe(true)
    const answered = { ...start, ['__proto__']: 'kept', note: 'n' }
    expect(isFormValid(fields, answered)).toBe(true)
    const wire = buildResponseData(fields, answered)
    expect(Object.getPrototypeOf(wire)).toBe(Object.prototype)
    expect(JSON.parse(JSON.stringify(wire))).toEqual(JSON.parse('{"__proto__":"kept","note":"n"}'))
  })

  it('starts blank when a date-time default cannot be read', () => {
    const fields = parseResponseSchema(schemaOf({ when: { type: 'string', format: 'date-time', default: 'soon' } }))
    expect(initialFormData(fields).when).toBe('')
  })
})

describe('scopeElicitations', () => {
  const here = { elicitation_id: 'a', conversation_id: 'c1' }
  const elsewhere = { elicitation_id: 'b', conversation_id: 'c2' }
  const unplaced = { elicitation_id: 'c' }

  it('drops questions of another conversation when one is opened', () => {
    expect(scopeElicitations([elsewhere, here], 'c1')).toEqual([here])
  })

  it('drops every question for a new chat', () => {
    expect(scopeElicitations([elsewhere, here, unplaced], null)).toEqual([])
  })

  it('never lets a question with no conversation block the next one', () => {
    // It would otherwise sit at the head of the queue over every later prompt.
    expect(scopeElicitations([unplaced, here], 'c1')).toEqual([here])
  })

  it('returns the same queue when nothing is out of place', () => {
    const queue = [here]
    expect(scopeElicitations(queue, 'c1')).toBe(queue)
    expect(scopeElicitations(null, 'c1')).toEqual([])
  })

  it('names the dropped questions no reopened conversation brings back', () => {
    expect(unplacedElicitations([elsewhere, here, unplaced])).toEqual([unplaced])
    expect(unplacedElicitations(null)).toEqual([])
  })
})

describe('fieldProblem', () => {
  it('names the rule an answer breaks', async () => {
    const { fieldProblem } = await import('../utils/elicitationSchema')
    const [name, count, , picks] = parseResponseSchema(schemaOf({
      name: { type: 'string', minLength: 2, maxLength: 3 },
      count: { type: 'integer', minimum: 1, maximum: 5 },
      note: { type: 'string', format: 'uri' },
      picks: { type: 'array', items: { type: 'string', enum: ['a', 'b', 'c'] }, minItems: 1, maxItems: 2 },
    }, ['name', 'count']))
    expect(fieldProblem(name, '')).toBe('Required.')
    expect(fieldProblem(name, 'A')).toBe('Use at least 2 characters.')
    expect(fieldProblem(name, 'ABCD')).toBe('Use at most 3 characters.')
    expect(fieldProblem(name, 'AB')).toBeNull()
    expect(fieldProblem(count, 2.5)).toBe('Enter a whole number.')
    expect(fieldProblem(count, 0)).toBe('Must be at least 1.')
    expect(fieldProblem(picks, ['a', 'b', 'c'])).toBe('Choose at most 2.')
    expect(fieldProblem(picks, [])).toBeNull()
  })
})

describe('elicitation queue bound', () => {
  it('ignores requests past the limit', () => {
    let queue = []
    for (let i = 0; i < MAX_QUEUED_ELICITATIONS + 5; i += 1) {
      queue = enqueueElicitation(queue, { elicitation_id: `e${i}` })
    }
    expect(queue).toHaveLength(MAX_QUEUED_ELICITATIONS)
    expect(queue[0].elicitation_id).toBe('e0')
  })
})
