/**
 * A re-run link: the address a published study's Re-run button opens (docs/webapp.md, "Re-run links"; the workbench's
 * docs/published-study.md defines the unit it comes from). It names the document to run, by address and SHA-256, and
 * the run's settings, each under the name POST /simulation/run takes it by. The run page prefills from it; the reader
 * still looks at the settings and sends the run as themselves.
 */

/** compose_api/simulation/labels.py: MAX_TAGS and MAX_DESCRIPTION. */
export const MAX_TAGS = 20
export const MAX_DESCRIPTION = 2000

/** The suffixes the run page takes for a process-bigraph document: the API types an upload by its exact suffix. */
const DOCUMENT_SUFFIXES = ['.pbg', '.omex']

export interface RerunLink {
  /** where the document is (https) */
  document: URL
  /** its SHA-256, lower-case hex: the bytes the study's snapshot names */
  sha256: string
  environment: string | null
  environmentVersion: number | null
  intervalTime: number | null
  tags: string[]
  description: string
}

type QueryValue = string | null | (string | null)[] | undefined
/** What the router gives for a query string (`LocationQuery`). */
export type RerunQuery = Record<string, QueryValue>

/** `null`: not a re-run link (no `document`). */
export type RerunParse = { link: RerunLink } | { error: string } | null

/** The one value a parameter holds: undefined when absent, '' for `?name` with no `=`. */
function one(query: RerunQuery, name: string): string | undefined {
  const value = query[name]
  if (Array.isArray(value)) throw new Error(`${name} is given more than once`)
  return value === null ? '' : value
}

function build(query: RerunQuery): RerunLink {
  const raw = one(query, 'document')?.trim()
  if (!raw) throw new Error('document is empty')
  let document: URL
  try {
    document = new URL(raw)
  } catch {
    throw new Error('document is not an address')
  }
  if (document.protocol !== 'https:') throw new Error('document must be an https address')
  if (document.username || document.password) throw new Error('document must not carry a user name or password')

  const sha256 = one(query, 'sha256')?.trim().toLowerCase()
  if (!sha256 || !/^[0-9a-f]{64}$/.test(sha256)) throw new Error('sha256 must be the document\'s 64 hexadecimal digits')

  const environment = one(query, 'environment')?.trim() || null

  const version = one(query, 'environment_version')?.trim()
  let environmentVersion: number | null = null
  if (version) {
    if (!/^[1-9]\d*$/.test(version) || !Number.isSafeInteger(Number(version))) {
      throw new Error('environment_version must be a whole number from 1')
    }
    if (!environment) throw new Error('environment_version needs an environment')
    environmentVersion = Number(version)
  }

  const interval = one(query, 'interval_time')?.trim()
  let intervalTime: number | null = null
  if (interval) {
    intervalTime = Number(interval)
    if (!Number.isFinite(intervalTime) || intervalTime < 0) throw new Error('interval_time must be a number from 0')
  }

  const given = query.tags ?? []
  const tags = (Array.isArray(given) ? given : [given]).map(t => (t ?? '').trim()).filter(Boolean)
  if (tags.length > MAX_TAGS) throw new Error(`a run takes at most ${MAX_TAGS} tags`)

  const description = one(query, 'description')?.trim() ?? ''
  if (description.length > MAX_DESCRIPTION) throw new Error(`description is longer than ${MAX_DESCRIPTION} characters`)

  return { document, sha256, environment, environmentVersion, intervalTime, tags, description }
}

/** What a query string says about a re-run; its error is the reader's to see, since the link is theirs to follow. */
export function parseRerunLink(query: RerunQuery): RerunParse {
  if (query.document === undefined) return null
  try {
    return { link: build(query) }
  } catch (e) {
    return { error: (e as Error).message }
  }
}

export async function sha256Hex(bytes: BufferSource): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', bytes)
  return Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, '0')).join('')
}

export type RerunStatus = 'fetching' | 'verified' | 'replaced'

/** What the page says of the link's document: still the file that was fetched and checked, or no longer what is sent. */
export function rerunStatus(fetched: File | null, attached: File | null): RerunStatus {
  return !fetched ? 'fetching' : attached === fetched ? 'verified' : 'replaced'
}

/** A document that arrives late is attached only where it fits (the archive mode), and never over the reader's own file. */
export function shouldAttach(mode: string, attached: File | null): boolean {
  return mode === 'archive' && !attached
}

function fileName(url: URL): string {
  const last = url.pathname.split('/').pop() ?? ''
  try {
    return decodeURIComponent(last)
  } catch {
    return last
  }
}

/**
 * The link's document as a file to upload. It is fetched without credentials, and loaded only if its bytes hash to
 * the link's SHA-256, so what is sent is what the study's snapshot names; otherwise this throws and the page offers the
 * ordinary upload.
 */
export async function fetchRerunDocument(link: RerunLink, fetcher: typeof fetch = fetch): Promise<File> {
  const name = fileName(link.document)
  if (!DOCUMENT_SUFFIXES.some(s => name.endsWith(s))) {
    throw new Error(`the document ${name || link.document.pathname} is not a .pbg or .omex file`)
  }
  let response: Response
  try {
    // no redirect to another host (whatever the page's policy is doing), and no stale copy from the browser's cache
    response = await fetcher(link.document, { credentials: 'omit', referrerPolicy: 'no-referrer', redirect: 'error', cache: 'no-cache' })
  } catch (e) {
    // the browser gives one message for an unreachable host, a host that refuses other sites, and this site's policy
    throw new Error(`the document could not be fetched from ${link.document.host} (${(e as Error).message}); the host must allow reading it from another site, this service must list it (WEBAPP_DOCUMENT_ORIGINS), and the address must not redirect (link its final address)`, { cause: e })
  }
  if (!response.ok) throw new Error(`${link.document.host} answered ${response.status} for the document`)
  const bytes = await response.arrayBuffer()
  const digest = await sha256Hex(bytes)
  if (digest !== link.sha256) {
    throw new Error(`the document's SHA-256 is ${digest}, not the ${link.sha256} the link names, so it was not loaded`)
  }
  return new File([bytes], name)
}
