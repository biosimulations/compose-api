import { describe, expect, it } from 'vitest'
import { runQuery } from '../app/composables/useSubmitRun'

describe('the query a run is submitted with', () => {
  it('carries an environment version with its environment', () => {
    expect(runQuery({ intervalTime: 10, environment: 'registry_env', environmentVersion: 7 }))
      .toMatchObject({ environment: 'registry_env', environment_version: 7 })
  })

  it('leaves the version out when there is no environment, or no version', () => {
    expect(runQuery({ intervalTime: 10, environment: null, environmentVersion: 7 }).environment_version).toBeUndefined()
    expect(runQuery({ intervalTime: 10, environment: undefined, environmentVersion: 7 }).environment_version).toBeUndefined()
    expect(runQuery({ intervalTime: 10, environment: 'registry_env', environmentVersion: null }).environment_version).toBeUndefined()
  })

  it('leaves out empty tags and a blank description, and trims the description', () => {
    expect(runQuery({ intervalTime: 1, tags: [], description: '  ' })).toMatchObject({ tags: undefined, description: undefined })
    expect(runQuery({ intervalTime: 1, tags: ['a'], description: ' why ' })).toMatchObject({ tags: ['a'], description: 'why' })
  })

  it('sends no visibility unless one is given, so the service decides (private signed in, public anonymous)', () => {
    expect(runQuery({ intervalTime: 1 }).visibility).toBeUndefined()
    expect(runQuery({ intervalTime: 1, visibility: 'public' }).visibility).toBe('public')
  })
})
