/**
 * Turns an MCP elicitation `requestedSchema` into form fields, and a filled
 * form back into the answer.
 *
 * The schema is the restricted, flat subset of JSON Schema the MCP
 * specification allows for elicitation: an object whose properties are
 * strings (optionally with a format or length limits), numbers, booleans,
 * single-choice enums (plain `enum`, or `oneOf`/`anyOf` of `const` + `title`,
 * or the older `enumNames`), and multi-choice arrays of those.
 */

function titledOptions(list) {
  if (!Array.isArray(list)) return null
  const options = list
    .filter(item => item && typeof item === 'object' && 'const' in item)
    .map(item => ({ value: item.const, label: String(item.title ?? item.const) }))
  return options.length > 0 ? options : null
}

function choiceOptions(prop) {
  if (!prop || typeof prop !== 'object') return null
  const titled = titledOptions(prop.oneOf) || titledOptions(prop.anyOf)
  if (titled) return titled
  if (Array.isArray(prop.enum)) {
    const names = Array.isArray(prop.enumNames) ? prop.enumNames : []
    return prop.enum.map((value, i) => ({ value, label: String(names[i] ?? value) }))
  }
  return null
}

/** Field descriptors for a requested schema; one `none` field for an empty schema. */
export function parseResponseSchema(schema) {
  if (!schema || typeof schema !== 'object') {
    return []
  }

  // An empty object schema asks for confirmation only.
  if (Object.keys(schema).length === 0 || (schema.properties && Object.keys(schema.properties).length === 0)) {
    return [{ name: 'none', type: 'none', required: false }]
  }

  const properties = schema.properties || {}
  const required = schema.required || []

  return Object.entries(properties).map(([name, prop]) => {
    const field = {
      name,
      type: prop.type || 'string',
      title: prop.title || '',
      description: prop.description || '',
      required: required.includes(name),
      default: prop.default,
      format: prop.format,
      minimum: prop.minimum,
      maximum: prop.maximum,
      minLength: prop.minLength,
      maxLength: prop.maxLength,
    }

    if (prop.type === 'array') {
      field.type = 'multiselect'
      field.options = choiceOptions(prop.items) || []
      field.minItems = prop.minItems
      field.maxItems = prop.maxItems
      return field
    }

    const options = choiceOptions(prop)
    if (options) {
      field.type = 'enum'
      field.options = options
      // Kept for callers that only need the raw values.
      field.enum = options.map(option => option.value)
    }
    return field
  })
}

// A `date-time` default is an RFC 3339 instant ("2027-01-15T09:30:00Z"), which
// a datetime-local input cannot show: it would look empty while the hidden
// default was still submitted. Give the input the local wall-clock text it
// understands; wireValue turns the answer back into an instant.
function localDateTimeText(value) {
  if (typeof value !== 'string' || !value) return ''
  const instant = new Date(value)
  if (Number.isNaN(instant.getTime())) return ''
  const pad = number => String(number).padStart(2, '0')
  const date = `${String(instant.getFullYear()).padStart(4, '0')}-${pad(instant.getMonth() + 1)}-${pad(instant.getDate())}`
  // Seconds and milliseconds only when present, so the untouched default
  // answers with exactly the instant it was given.
  const millis = instant.getMilliseconds()
  const seconds = instant.getSeconds() || millis
    ? `:${pad(instant.getSeconds())}${millis ? `.${String(millis).padStart(3, '0')}` : ''}`
    : ''
  return `${date}T${pad(instant.getHours())}:${pad(instant.getMinutes())}${seconds}`
}

// The dialog's Accept button is not a form submit, so the browser's own
// checks for these input types never run; a malformed answer would reach the
// server, fail its schema, and fail the tool call with it.
function matchesFormat(format, text) {
  if (format === 'email') return /^[^\s@]+@[^\s@]+$/.test(text)
  if (format === 'uri') {
    try {
      return Boolean(new URL(text).protocol)
    } catch {
      return false
    }
  }
  if (format === 'date') {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(text)) return false
    const day = new Date(`${text}T00:00:00Z`)
    return !Number.isNaN(day.getTime()) && day.toISOString().slice(0, 10) === text
  }
  if (format === 'date-time') return !Number.isNaN(new Date(text).getTime())
  return true
}

// Property names come from the server's schema. Plain assignment of a name
// like `__proto__` would set the object's prototype instead of a field, and
// the answer would silently lose it; define it as an own property instead.
function setField(data, name, value) {
  Object.defineProperty(data, name, { value, enumerable: true, writable: true, configurable: true })
}

/** The starting value of every field. */
export function initialFormData(fields) {
  const data = {}
  fields.forEach(field => {
    if (field.type === 'none') return
    if (field.default !== undefined) {
      setField(data, field.name, field.format === 'date-time' ? localDateTimeText(field.default) : field.default)
    } else if (field.type === 'boolean') {
      setField(data, field.name, false)
    } else if (field.type === 'multiselect') {
      setField(data, field.name, [])
    } else {
      setField(data, field.name, '')
    }
  })
  return data
}

function isBlank(value) {
  return value === '' || value === null || value === undefined
}

// An empty optional list that the schema would reject (minItems > 0).
function isUnansweredList(field, value) {
  return field.type === 'multiselect' && Array.isArray(value) && value.length === 0 && field.minItems > 0
}

// An optional field the user left alone, which is omitted from the answer.
function isUnanswered(field, value) {
  return !field.required && (isBlank(value) || isUnansweredList(field, value))
}

const FORMAT_HINTS = {
  email: 'Enter an email address.',
  uri: 'Enter a full address, such as https://example.com.',
  date: 'Enter a valid date.',
  'date-time': 'Enter a valid date and time.',
}

const plural = (count, word) => `${count} ${word}${count === 1 ? '' : 's'}`

/**
 * Why one field's answer would be refused by the server's schema, or null.
 *
 * A required field left blank reports 'Required.'; the dialog shows that one
 * through the field's required marker and every other reason under the field.
 */
export function fieldProblem(field, value) {
  if (field.type === 'none' || field.type === 'boolean') return null
  if (field.type === 'multiselect') {
    const count = Array.isArray(value) ? value.length : 0
    // `required` only means the property is present; how many must be picked
    // is minItems. An optional list left empty is omitted from the answer.
    const minimum = typeof field.minItems === 'number' ? field.minItems : 0
    if (count < minimum && (field.required || count > 0)) return `Choose at least ${minimum}.`
    if (typeof field.maxItems === 'number' && count > field.maxItems) return `Choose at most ${field.maxItems}.`
    return null
  }
  if (isBlank(value)) return field.required ? 'Required.' : null
  if (field.type === 'number' || field.type === 'integer') {
    if (typeof value !== 'number' || Number.isNaN(value)) return 'Enter a number.'
    if (field.type === 'integer' && !Number.isInteger(value)) return 'Enter a whole number.'
    if (typeof field.minimum === 'number' && value < field.minimum) return `Must be at least ${field.minimum}.`
    if (typeof field.maximum === 'number' && value > field.maximum) return `Must be at most ${field.maximum}.`
    return null
  }
  if (field.type === 'string') {
    const text = String(value)
    // JSON Schema lengths count code points, not UTF-16 units (`.length`).
    const length = [...text].length
    if (typeof field.minLength === 'number' && length < field.minLength) return `Use at least ${plural(field.minLength, 'character')}.`
    if (typeof field.maxLength === 'number' && length > field.maxLength) return `Use at most ${plural(field.maxLength, 'character')}.`
    if (field.format && !matchesFormat(field.format, text)) return FORMAT_HINTS[field.format] || 'Check the format.'
  }
  return null
}

/** Whether one field holds an answer the server's schema will accept. */
export function isFieldValid(field, value) {
  return fieldProblem(field, value) === null
}

/** Whether the whole form can be accepted. */
export function isFormValid(fields, formData) {
  return fields.every(field => isFieldValid(field, formData[field.name]))
}

/**
 * The `data` of an accepted elicitation response.
 *
 * Confirmation-only requests answer null, a single `value` field answers the
 * bare value, anything else answers an object. Optional fields left blank are
 * omitted: the schema has no null type, so a blank optional number or choice
 * would fail the server's validation.
 */
export function buildResponseData(fields, formData) {
  const inputs = fields.filter(field => field.type !== 'none')
  if (inputs.length === 0) return null
  if (inputs.length === 1 && inputs[0].name === 'value') {
    // An optional value left blank answers with an empty object, not `""`:
    // the backend wraps a bare value as {value: ...}, and a blank number or
    // choice there fails the schema and with it the whole tool call.
    if (isUnanswered(inputs[0], formData.value)) return {}
    return wireValue(inputs[0], formData.value)
  }
  const data = {}
  inputs.forEach(field => {
    const value = formData[field.name]
    if (isUnanswered(field, value)) return
    setField(data, field.name, wireValue(field, value))
  })
  return data
}

// A datetime-local input yields local wall-clock time with no offset, which
// is not a valid `date-time`; send the instant it names instead. An untouched
// default answers with the default's own instant: in the hour repeated when
// daylight saving ends, the wall-clock text names two instants and reading it
// back would pick the wrong one.
function wireValue(field, value) {
  if (field.format === 'date-time' && typeof value === 'string' && value) {
    if (value === localDateTimeText(field.default)) return new Date(field.default).toISOString()
    const instant = new Date(value)
    return Number.isNaN(instant.getTime()) ? value : instant.toISOString()
  }
  return value
}

/** The label shown for a field: its schema title, else a readable form of its name. */
export function fieldLabel(field) {
  if (field.title) return field.title
  if (field.name === 'value') return 'Value'
  return field.name
    .split('_')
    .map(word => word.charAt(0).toUpperCase() + word.slice(1))
    .join(' ')
}

/** `url` when it is an absolute http(s) URL, otherwise null. */
export function safeElicitationUrl(url) {
  if (typeof url !== 'string' || !url.trim()) return null
  try {
    const parsed = new URL(url.trim())
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed.href : null
  } catch {
    return null
  }
}

const INPUT_TYPE_BY_FORMAT = {
  email: 'email',
  uri: 'url',
  date: 'date',
  'date-time': 'datetime-local',
}

/** The HTML input type for a string field's `format`. */
export function inputTypeForFormat(format) {
  return INPUT_TYPE_BY_FORMAT[format] || 'text'
}
