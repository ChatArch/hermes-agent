import type { NavigateFunction } from 'react-router'
import { beforeEach, expect, it, vi } from 'vitest'

import { navigateWithFeedback } from './stable-navigate'

const { notifyError } = vi.hoisted(() => ({ notifyError: vi.fn() }))

vi.mock('@/i18n', () => ({ runtimeTranslations: () => ({ errors: { genericFailure: 'Could not open page' } }) }))
vi.mock('@/store/notifications', () => ({ notifyError }))

beforeEach(() => notifyError.mockClear())

it('keeps synchronous navigation immediate and forwards route options and history offsets', () => {
  const navigate = vi.fn() as unknown as NavigateFunction

  navigateWithFeedback(navigate, '/settings')
  expect(navigate).toHaveBeenLastCalledWith('/settings')
  navigateWithFeedback(navigate, '/settings', { replace: true })
  expect(navigate).toHaveBeenLastCalledWith('/settings', { replace: true })
  navigateWithFeedback(navigate, -1)
  expect(navigate).toHaveBeenLastCalledWith(-1)
  expect(notifyError).not.toHaveBeenCalled()
})

it('reports synchronous and asynchronous navigation failures without an unhandled rejection', async () => {
  const failure = new Error('route unavailable')
  const throwing = vi.fn(() => {
    throw failure
  }) as unknown as NavigateFunction
  const rejecting = vi.fn(() => Promise.reject(failure)) as unknown as NavigateFunction

  expect(() => navigateWithFeedback(throwing, '/settings')).not.toThrow()
  navigateWithFeedback(rejecting, '/settings')
  await Promise.resolve()
  expect(notifyError).toHaveBeenCalledTimes(2)
  expect(notifyError).toHaveBeenLastCalledWith(failure, 'Could not open page')
})
