// SPDX-FileCopyrightText: 2026 Hushh Labs
// SPDX-License-Identifier: Apache-2.0
//
// Hussh One identity/vault bridge (fork-owned). Kept out of upstream's
// api/*.ts split because it has no upstream equivalent — re-homed here so it
// survives the api/ refactor while following the same hermesApi/profileScoped
// call convention as the rest of api/.
import { getApiRequestProfile, hermesApi, profileScoped } from './client'

export type HusshOneEnvironment = 'dev' | 'production' | 'stage' | 'uat'

/** One environment's own link. A profile can hold one of each, side by side. */
export interface HusshOneEnvironmentLink {
  environment: HusshOneEnvironment
  active: boolean
  connected: boolean
  account_email: string | null
  vault_enrolled: boolean
  approval: 'error' | 'waiting' | null
}

export interface HusshOneStatus {
  identity: {
    connected: boolean
    environment: string
    device_id: string | null
    account_email: string | null
    profile_id: string
  }
  vault: {
    connected: boolean
    enrolled: boolean
    unlocked: boolean
    profile_locked: boolean
    device_id: string | null
    profile_id: string
  }
  authorization: {
    status: 'idle' | 'waiting' | 'connected' | 'error'
    error?: string | null
  }
  onboarding: {
    remote_vault: 'not_connected' | 'available' | 'not_created' | 'unavailable'
  }
  // Absent when an older gateway answers.
  environments?: HusshOneEnvironmentLink[]
}

export function getHusshOneStatus(): Promise<HusshOneStatus> {
  return hermesApi<HusshOneStatus>({
    ...profileScoped(),
    path: '/api/hussh-one/status'
  })
}

/** Blank connects the environment this profile is using. */
export function connectHusshOne(
  environment?: HusshOneEnvironment,
  deviceName = 'Hermes on Mac'
): Promise<{
  status: 'waiting'
  authorization_url: string
  expires_in: number
}> {
  return hermesApi({
    ...profileScoped(),
    path: '/api/hussh-one/connect',
    method: 'POST',
    body: { device_name: deviceName, ...(environment ? { environment } : {}) }
  })
}

/** Use another environment that is already linked. Removes nothing. */
export function selectHusshOneEnvironment(environment: HusshOneEnvironment): Promise<{
  environment: HusshOneEnvironment
  environments: HusshOneEnvironmentLink[]
}> {
  return hermesApi({
    ...profileScoped(),
    path: '/api/hussh-one/environment',
    method: 'POST',
    body: { environment }
  })
}

export function enrollHusshOneVault(profile?: null | string): Promise<{
  status?: 'canceled'
  enrolled: boolean
  unlocked: boolean
  contract_compatible: boolean
  native_connector_ready: boolean
}> {
  // Native vault enrollment is a dedicated preload bridge call (not a REST
  // request), so it bypasses hermesApi/connectionScoped and resolves the
  // profile itself.
  if (!window.hermesDesktop?.enrollHusshOneVault) {
    return Promise.reject(new Error('Hussh One vault enrollment requires the native desktop app.'))
  }
  return window.hermesDesktop.enrollHusshOneVault(profile ?? getApiRequestProfile())
}

export function unlockHusshOneVault(): Promise<{ unlocked: boolean }> {
  return hermesApi({
    ...profileScoped(),
    path: '/api/hussh-one/vault/unlock',
    method: 'POST'
  })
}

export function lockHusshOneVault(): Promise<{ locked: boolean }> {
  return hermesApi({
    ...profileScoped(),
    path: '/api/hussh-one/vault/lock',
    method: 'POST'
  })
}

/** Names the environment on screen, so a switch made elsewhere cannot redirect it. */
export function disconnectHusshOne(environment?: string): Promise<{ connected: boolean; revoked: boolean }> {
  return hermesApi({
    ...profileScoped(),
    path: `/api/hussh-one/connection${environment ? `?environment=${encodeURIComponent(environment)}` : ''}`,
    method: 'DELETE'
  })
}
