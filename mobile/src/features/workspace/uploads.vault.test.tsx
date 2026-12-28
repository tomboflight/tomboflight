/// <reference types="jest" />

import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react-native';
import UploadsScreen from '../../../app/(app)/uploads';
import { fetchAccessContext, fetchFamilyTree, uploadVaultFile } from '../../services/api';

jest.mock('expo-router', () => ({ Link: () => null }));
jest.mock('expo-image-picker', () => ({}));
jest.mock('expo-document-picker', () => ({
  getDocumentAsync: async () => ({
    canceled: false,
    assets: [{ uri: 'file:///fixture.jpg', name: 'fixture.jpg', mimeType: 'image/jpeg' }]
  })
}));
jest.mock('../../components/ScreenContainer', () => ({
  ScreenContainer: ({ children }: { children: React.ReactNode }) => children
}));
jest.mock('../../services/api', () => ({
  fetchAccessContext: jest.fn(),
  fetchFamilyTree: jest.fn(),
  fetchFamilyUploads: async () => ({ uploads: [] }),
  fetchCinematicAssets: async () => ({ items: [] }),
  uploadVaultFile: jest.fn(async () => ({ upload_status: { state: 'ready' } }))
}));

const workspace = {
  status: 'active',
  active_project_id: 'project-1',
  active_family_id: 'family-1',
  package_lane: 'household',
  entitlements: { can_use_personal_vault: false, can_use_household_vault: true }
};

async function chooseVault(overrides: Record<string, unknown> = {}, withMember = false) {
  jest.mocked(fetchAccessContext).mockResolvedValue({ ...workspace, ...overrides });
  jest.mocked(fetchFamilyTree).mockResolvedValue({
    members: withMember ? [{ id: 'member-1', full_name: 'Test Member' }] : []
  });
  render(<UploadsScreen />);
  fireEvent.press(await screen.findByLabelText('Choose vault upload'));
  fireEvent.press(screen.getByLabelText('Choose upload file'));
  await screen.findByText('fixture.jpg');
}

function confirmAndSubmit() {
  fireEvent(screen.getByLabelText('Confirm upload consent'), 'valueChange', true);
  fireEvent(screen.getByLabelText('Confirm upload authority'), 'valueChange', true);
  fireEvent.press(screen.getByLabelText('Submit secure upload'));
}

describe('mobile Vault destination', () => {
  it('uploads an owner-only Legacy Plus household file without a member', async () => {
    await chooseVault();
    confirmAndSubmit();
    await waitFor(() => expect(uploadVaultFile).toHaveBeenCalledWith(expect.objectContaining({
      projectId: 'project-1', familyId: 'family-1', memberId: undefined,
      vaultScope: 'household', privacyScope: 'private_to_owner'
    })));
  });

  it('attaches an explicitly selected member without widening privacy', async () => {
    await chooseVault({}, true);
    fireEvent.press(screen.getByText('Test Member'));
    confirmAndSubmit();
    await waitFor(() => expect(uploadVaultFile).toHaveBeenCalledWith(expect.objectContaining({
      vaultScope: 'household', memberId: 'member-1', privacyScope: 'private_to_owner'
    })));
  });

  it('preserves the personal destination when both scopes are granted', async () => {
    await chooseVault({ entitlements: { can_use_personal_vault: true, can_use_household_vault: true } }, true);
    confirmAndSubmit();
    await waitFor(() => expect(uploadVaultFile).toHaveBeenCalledWith(expect.objectContaining({
      vaultScope: 'personal', memberId: 'member-1', privacyScope: 'private_to_owner'
    })));
  });

  it.each([
    { status: 'blocked' },
    { entitlements: { can_use_linked_household_vault: true } },
    { entitlements: { can_use_household_vault: false }, active_entitlements: ['can_use_household_vault'] }
  ])('declines unavailable scopes without guessing from the package lane (%#)', async (overrides) => {
    await chooseVault(overrides, true);
    confirmAndSubmit();
    expect(uploadVaultFile).not.toHaveBeenCalled();
  });

  it('still requires both attestations for household uploads', async () => {
    await chooseVault();
    fireEvent.press(screen.getByLabelText('Submit secure upload'));
    expect(screen.getByText('Both consent and upload-authority confirmations are required.')).toBeTruthy();
    expect(uploadVaultFile).not.toHaveBeenCalled();
  });
});
