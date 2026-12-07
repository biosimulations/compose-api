import { createServer, type Server } from 'node:http'
import type { AddressInfo } from 'node:net'
import { afterAll, beforeAll, describe, expect, it } from 'vitest'
import { MAX_DESCRIPTION, MAX_TAGS, fetchRerunDocument, parseRerunLink, rerunStatus, sha256Hex, shouldAttach, type RerunLink } from '../app/utils/rerun'

const BODY = new TextEncoder().encode('{"state": {}, "composition": "a re-run document"}')
const SHA = 'a'.repeat(64)
const link = (query: Record<string, string | null | (string | null)[]> = {}) => parseRerunLink({
  document: 'https://example.github.io/study/rerun/one.pbg',
  sha256: SHA,
  ...query
})

describe('a re-run link', () => {
  it('is not one without a document', () => {
    expect(parseRerunLink({})).toBeNull()
    expect(parseRerunLink({ environment: 'registry_env', interval_time: '10' })).toBeNull()
  })

  it('takes a document and its SHA-256 alone', () => {
    const parsed = link()
    expect(parsed).toEqual({
      link: {
        document: new URL('https://example.github.io/study/rerun/one.pbg'),
        sha256: SHA,
        environment: null,
        environmentVersion: null,
        intervalTime: null,
        tags: [],
        description: ''
      }
    })
  })

  it('reads every setting by the name POST /simulation/run takes it by', () => {
    const parsed = link({
      environment: ' mash-bb433b1002 ',
      environment_version: '3',
      interval_time: '86400',
      tags: ['nfkb-s3-distance-rerun', ' ', 'reader'],
      description: ' one configuration '
    }) as { link: RerunLink }
    expect(parsed.link).toMatchObject({
      environment: 'mash-bb433b1002',
      environmentVersion: 3,
      intervalTime: 86400,
      tags: ['nfkb-s3-distance-rerun', 'reader'],
      description: 'one configuration'
    })
  })

  it('takes a single tag, a zero interval and an upper-case digest', () => {
    const parsed = link({ tags: 'only', interval_time: '0', sha256: 'A'.repeat(64) }) as { link: RerunLink }
    expect(parsed.link).toMatchObject({ tags: ['only'], intervalTime: 0, sha256: SHA })
  })

  it.each([
    ['an empty document', { document: '' }, 'document is empty'],
    ['a document with no value', { document: null }, 'document is empty'],
    ['a document that is not an address', { document: 'not a url' }, 'document is not an address'],
    ['a plain http document', { document: 'http://example.org/a.pbg' }, 'https'],
    ['a javascript: document', { document: 'javascript:alert(1)' }, 'https'],
    ['a file: document', { document: 'file:///etc/passwd' }, 'https'],
    ['a document with a password', { document: 'https://user:secret@example.org/a.pbg' }, 'user name or password'],
    ['a document given twice', { document: ['https://a.example/a.pbg', 'https://b.example/b.pbg'] }, 'more than once'],
    ['no digest', { sha256: '' }, 'sha256'],
    ['a short digest', { sha256: 'abc' }, 'sha256'],
    ['a digest with a non-hex digit', { sha256: 'g'.repeat(64) }, 'sha256'],
    ['a digest one digit short', { sha256: 'a'.repeat(63) }, 'sha256'],
    ['a digest one digit long', { sha256: 'a'.repeat(65) }, 'sha256'],
    ['a digest with a stray digit in front', { sha256: 'x' + 'a'.repeat(64) }, 'sha256'],
    ['a version with no environment', { environment_version: '3' }, 'needs an environment'],
    ['version 0', { environment: 'e', environment_version: '0' }, 'whole number'],
    ['a fractional version', { environment: 'e', environment_version: '1.5' }, 'whole number'],
    ['a non-numeric version', { environment: 'e', environment_version: 'latest' }, 'whole number'],
    ['a version past what a number holds exactly', { environment: 'e', environment_version: '9'.repeat(20) }, 'whole number'],
    ['a negative interval', { interval_time: '-1' }, 'interval_time'],
    ['a non-numeric interval', { interval_time: 'soon' }, 'interval_time'],
    ['an infinite interval', { interval_time: 'Infinity' }, 'interval_time'],
    ['too many tags', { tags: Array.from({ length: MAX_TAGS + 1 }, (_, i) => `t${i}`) }, 'at most'],
    ['a long description', { description: 'x'.repeat(MAX_DESCRIPTION + 1) }, 'longer than']
  ])('is refused with %s, in words', (_name, query, words) => {
    const parsed = link(query as Record<string, string | null | (string | null)[]>)
    expect(parsed).toHaveProperty('error')
    expect((parsed as { error: string }).error).toContain(words)
  })

  it('takes exactly the most tags and the longest description a run takes', () => {
    const parsed = link({
      tags: Array.from({ length: MAX_TAGS }, (_, i) => `t${i}`),
      description: 'x'.repeat(MAX_DESCRIPTION)
    })
    expect(parsed).toHaveProperty('link')
  })
})

describe('the page\'s decisions about the link\'s document', () => {
  const fetched = new File(['a'], 'one.pbg')
  const mine = new File(['a'], 'one.pbg') // the same name and bytes: still not the file that was checked

  it('says fetching until a document has been fetched and checked', () => {
    expect(rerunStatus(null, null)).toBe('fetching')
    expect(rerunStatus(null, mine)).toBe('fetching')
  })

  it('says verified only while the attached file is the one that was checked', () => {
    expect(rerunStatus(fetched, fetched)).toBe('verified')
    expect(rerunStatus(fetched, mine)).toBe('replaced')
    expect(rerunStatus(fetched, null)).toBe('replaced')
  })

  it('attaches a late document only in the archive mode and never over the reader\'s file', () => {
    expect(shouldAttach('archive', null)).toBe(true)
    expect(shouldAttach('archive', mine)).toBe(false)
    expect(shouldAttach('copasi', null)).toBe(false)
    expect(shouldAttach('tellurium', null)).toBe(false)
  })
})

describe('SHA-256', () => {
  it('is the standard digest (FIPS 180-2 test vector for "abc")', async () => {
    expect(await sha256Hex(new TextEncoder().encode('abc')))
      .toBe('ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad')
  })
})

describe('the document a re-run link names', () => {
  let server: Server
  let base: string
  let sha: string
  const served = new Map<string, { status: number, body: Uint8Array }>()
  const redirected = new Map<string, string>()

  beforeAll(async () => {
    sha = await sha256Hex(BODY)
    served.set('/rerun/one.pbg', { status: 200, body: BODY })
    served.set('/rerun/other.pbg', { status: 200, body: new TextEncoder().encode('{}') })
    served.set('/rerun/gone.pbg', { status: 404, body: new TextEncoder().encode('not found') })
    served.set('/rerun/some%20name.omex', { status: 200, body: BODY })
    served.set('/rerun/notes.txt', { status: 200, body: BODY })
    served.set('/rerun/Upper.PBG', { status: 200, body: BODY })
    redirected.set('/rerun/moved.pbg', '/rerun/one.pbg')
    server = createServer((req, res) => {
      const to = redirected.get(req.url ?? '')
      if (to) {
        res.writeHead(302, { location: to, 'access-control-allow-origin': '*' })
        res.end()
        return
      }
      const hit = served.get(req.url ?? '')
      res.writeHead(hit?.status ?? 404, { 'access-control-allow-origin': '*' })
      res.end(hit?.body ?? '')
    })
    await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve))
    base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`
  })
  afterAll(() => new Promise<void>(resolve => server.close(() => resolve())))

  // the parser takes https only; the loader is given an address directly so it can reach a local server
  const at = (path: string, digest: string): RerunLink => ({
    document: new URL(base + path), sha256: digest, environment: null, environmentVersion: null, intervalTime: null,
    tags: [], description: ''
  })

  it('is loaded as a file of that name when its bytes hash to the link\'s digest', async () => {
    const file = await fetchRerunDocument(at('/rerun/one.pbg', sha))
    expect(file.name).toBe('one.pbg')
    expect(new Uint8Array(await file.arrayBuffer())).toEqual(BODY)
  })

  it('keeps the name a percent-encoded address gives it', async () => {
    expect((await fetchRerunDocument(at('/rerun/some%20name.omex', sha))).name).toBe('some name.omex')
  })

  it('is not loaded when its bytes are not the ones the link names', async () => {
    await expect(fetchRerunDocument(at('/rerun/other.pbg', sha))).rejects.toThrow(/not the .* the link names, so it was not loaded/)
  })

  it('is not loaded when its address answers an error', async () => {
    await expect(fetchRerunDocument(at('/rerun/gone.pbg', sha))).rejects.toThrow(/answered 404/)
  })

  it('is refused by its suffix before anything is fetched', async () => {
    const never = (() => { throw new Error('fetched') }) as unknown as typeof fetch
    await expect(fetchRerunDocument(at('/rerun/notes.txt', sha), never)).rejects.toThrow(/not a \.pbg or \.omex file/)
  })

  it('is refused by its exact suffix: the API takes .pbg and .omex only, so .PBG would fail at submit', async () => {
    const never = (() => { throw new Error('fetched') }) as unknown as typeof fetch
    await expect(fetchRerunDocument(at('/rerun/Upper.PBG', sha), never)).rejects.toThrow(/not a \.pbg or \.omex file/)
  })

  it('is not typed by a query string or fragment that ends in .pbg', async () => {
    const never = (() => { throw new Error('fetched') }) as unknown as typeof fetch
    await expect(fetchRerunDocument(at('/rerun/notes.txt?as=.pbg', sha), never)).rejects.toThrow(/not a \.pbg or \.omex file/)
    await expect(fetchRerunDocument(at('/rerun/notes.txt#.pbg', sha), never)).rejects.toThrow(/not a \.pbg or \.omex file/)
  })

  it('is not followed through a redirect, even to the right bytes', async () => {
    await expect(fetchRerunDocument(at('/rerun/moved.pbg', sha))).rejects.toThrow(/could not be fetched from 127\.0\.0\.1/)
  })

  it('says so when the host cannot be reached', async () => {
    const closed = createServer()
    await new Promise<void>(resolve => closed.listen(0, '127.0.0.1', resolve))
    const port = (closed.address() as AddressInfo).port
    await new Promise<void>(resolve => closed.close(() => resolve()))
    const unreachable = { ...at('/rerun/one.pbg', sha), document: new URL(`http://127.0.0.1:${port}/rerun/one.pbg`) }
    await expect(fetchRerunDocument(unreachable)).rejects.toThrow(/could not be fetched from 127\.0\.0\.1/)
  })

  it('is fetched without credentials, a referrer, a redirect or a cached copy', async () => {
    let seen: RequestInit | undefined
    const spy = (async (_url: URL, init?: RequestInit) => {
      seen = init
      return new Response(BODY)
    }) as unknown as typeof fetch
    await fetchRerunDocument(at('/rerun/one.pbg', sha), spy)
    expect(seen).toMatchObject({ credentials: 'omit', referrerPolicy: 'no-referrer', redirect: 'error', cache: 'no-cache' })
  })
})
