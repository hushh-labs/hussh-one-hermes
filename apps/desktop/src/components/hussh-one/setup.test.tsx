// SPDX-FileCopyrightText: 2026 Hushh Labs
// SPDX-License-Identifier: Apache-2.0

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { $activeGatewayProfile } from '@/store/profile'

import { HusshOneSetup, husshOneStatusLabel } from './setup'

const connectHusshOne = vi.fn()
const disconnectHusshOne = vi.fn()
const enrollHusshOneVault = vi.fn()
const getHusshOneStatus = vi.fn()
const lockHusshOneVault = vi.fn()
const selectHusshOneEnvironment = vi.fn()
const setApiRequestProfile = vi.hoisted(() => vi.fn())
const unlockHusshOneVault = vi.fn()

vi.mock('@/hermes', () => ({
  connectHusshOne: (environment?: string) => connectHusshOne(environment),
  disconnectHusshOne: (environment?: string) => disconnectHusshOne(environment),
  enrollHusshOneVault: (profile?: string | null) => enrollHusshOneVault(profile),
  getHusshOneStatus: () => getHusshOneStatus(),
  lockHusshOneVault: () => lockHusshOneVault(),
  selectHusshOneEnvironment: (environment: string) => selectHusshOneEnvironment(environment),
  setApiRequestProfile: (...args: unknown[]) => setApiRequestProfile(...args),
  unlockHusshOneVault: () => unlockHusshOneVault()
}))

const disconnected = {
  authorization: { status: 'idle' as const },
  identity: { account_email: null, connected: false, device_id: null, environment: 'uat', profile_id: 'default' },
  onboarding: { remote_vault: 'not_connected' as const },
  vault: {
    connected: false,
    device_id: null,
    enrolled: false,
    profile_id: 'default',
    profile_locked: true,
    unlocked: false
  }
}

function renderSetup() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })

  return render(
    <QueryClientProvider client={client}>
      <HusshOneSetup />
    </QueryClientProvider>
  )
}

describe('HusshOneSetup', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    $activeGatewayProfile.set('default')
    getHusshOneStatus.mockResolvedValue(disconnected)
    connectHusshOne.mockResolvedValue({
      authorization_url: 'https://example.test/connect',
      expires_in: 300,
      status: 'waiting'
    })
    enrollHusshOneVault.mockResolvedValue({
      contract_compatible: true,
      enrolled: true,
      native_connector_ready: true,
      unlocked: true
    })
    lockHusshOneVault.mockResolvedValue({ locked: true })
    unlockHusshOneVault.mockResolvedValue({ unlocked: true })
    disconnectHusshOne.mockResolvedValue({ connected: false, revoked: true })
  })

  it('offers browser connection from persistent settings', async () => {
    renderSetup()

    expect(await screen.findByText('Not connected')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Connect in browser' })).toBeTruthy()
  })

  it('uses the native prompt bridge so the renderer never contains a vault passphrase field', async () => {
    getHusshOneStatus.mockResolvedValue({
      ...disconnected,
      identity: { ...disconnected.identity, account_email: 'owner@example.com', connected: true },
      vault: { ...disconnected.vault, connected: true }
    })
    renderSetup()

    await screen.findByRole('button', { name: 'Secure this device' })
    expect(screen.queryByLabelText('Hussh One vault passphrase')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Secure this device' }))

    await waitFor(() => expect(enrollHusshOneVault).toHaveBeenCalledWith('default'))
  })

  it('offers disconnect before vault enrollment so a retry cannot trap an account', async () => {
    getHusshOneStatus.mockResolvedValue({
      ...disconnected,
      identity: { ...disconnected.identity, account_email: 'owner@example.com', connected: true },
      vault: { ...disconnected.vault, connected: true }
    })
    renderSetup()

    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect' }))

    await waitFor(() => expect(disconnectHusshOne).toHaveBeenCalledWith('uat'))
  })

  it('shows the verified account and first-vault action after browser approval', async () => {
    getHusshOneStatus.mockResolvedValue({
      ...disconnected,
      identity: { ...disconnected.identity, account_email: 'owner@example.com', connected: true },
      onboarding: { remote_vault: 'not_created' },
      vault: { ...disconnected.vault, connected: true }
    })
    renderSetup()

    expect(await screen.findByText('Create your vault')).toBeTruthy()
    expect(screen.getByText(/Connected as owner@example.com/)).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Create vault and secure this device' })).toBeTruthy()
  })

  describe('environments', () => {
    const link = { account_email: null, active: false, approval: null, connected: false, vault_enrolled: false }

    const sideBySide = {
      ...disconnected,
      environments: [
        { ...link, environment: 'production' as const },
        { ...link, account_email: 'stage@example.com', connected: true, environment: 'stage' as const },
        { ...link, account_email: 'uat@example.com', active: true, connected: true, environment: 'uat' as const },
        { ...link, environment: 'dev' as const }
      ],
      identity: { ...disconnected.identity, account_email: 'uat@example.com', connected: true }
    }

    it('shows every link and switches to one without disconnecting another', async () => {
      getHusshOneStatus.mockResolvedValue(sideBySide)
      selectHusshOneEnvironment.mockResolvedValue({ environment: 'stage', environments: [] })
      renderSetup()

      const list = await screen.findByRole('list', { name: 'Hussh One environments', hidden: true })
      expect(Array.from(list.children, row => row.querySelector('p')?.textContent)).toEqual([
        'Production',
        'Stage',
        'UAT',
        'Dev'
      ])
      expect(screen.queryByRole('button', { name: 'Use UAT', hidden: true })).toBeNull()

      fireEvent.click(screen.getByRole('button', { name: 'Use Stage', hidden: true }))

      await waitFor(() => expect(selectHusshOneEnvironment).toHaveBeenCalledWith('stage'))
      await waitFor(() => expect(getHusshOneStatus).toHaveBeenCalledTimes(2))
      expect(disconnectHusshOne).not.toHaveBeenCalled()
    })

    it('connects an unlinked environment by name', async () => {
      const openExternal = vi.fn().mockResolvedValue(undefined)
      vi.stubGlobal('hermesDesktop', { openExternal })
      getHusshOneStatus.mockResolvedValue(sideBySide)
      renderSetup()

      fireEvent.click(await screen.findByRole('button', { name: 'Connect Production', hidden: true }))

      await waitFor(() => expect(connectHusshOne).toHaveBeenCalledWith('production'))
      await waitFor(() => expect(openExternal).toHaveBeenCalledWith('https://example.test/connect'))
      vi.unstubAllGlobals()
    })

    it('says why a switch was refused', async () => {
      getHusshOneStatus.mockResolvedValue(sideBySide)
      selectHusshOneEnvironment.mockRejectedValue(new Error('Connect it first.'))
      renderSetup()

      fireEvent.click(await screen.findByRole('button', { name: 'Use Stage', hidden: true }))

      expect(await screen.findByText('Connect it first.')).toBeTruthy()
    })

    it('stays out of the way when the gateway does not report environments', async () => {
      renderSetup()

      await screen.findByText('Not connected')
      expect(screen.queryByText('Advanced')).toBeNull()
    })
  })

  it('does not call a dashboard-unlocked vault ready for chat PKM writes', () => {
    expect(
      husshOneStatusLabel({
        ...disconnected,
        identity: { ...disconnected.identity, account_email: 'owner@example.com', connected: true },
        vault: { ...disconnected.vault, connected: true, enrolled: true, unlocked: true }
      })
    ).toBe('Vault unlocked locally')
  })
})
