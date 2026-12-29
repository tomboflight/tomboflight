# Tomb of Light Mobile

Customer-facing iOS and Android app for Tomb of Light.

## Stack

- Expo
- React Native
- TypeScript
- Expo Router

## Commands

```bash
nvm use
npm ci
npm run typecheck
npm test
npx expo-doctor
npm run start
npm run build:web
```

## Dependency compatibility

Expo SDK 53 uses older interfaces for archive extraction, image dimensions
and query decoding. The small local packages in `tools/` adapt these calls
to patched upstream releases. Keep the npm aliases and the scoped overrides
together when refreshing the lockfile. Expo Router 5.1 imports `query-string`
directly, so the app declares it explicitly.

Keep the scoped glob pins together while Expo SDK 53 needs both `glob.stream`
and `globStream`. Glob 15 removed these interfaces. A successful prebuild can
still miss native modules, so the compatibility suite checks actual Android
and iOS autolinking as well as CLI asset discovery.

`npm test` runs the compatibility checks before Jest. After changing dependencies,
run `npm ci`, `npm audit --audit-level=low`, the tests and type check, then
export web, Android and iOS bundles. When upgrading Expo, review which adapters
and overrides are still needed and verify template extraction in a clean prebuild.

## Environment

```bash
# Same-Mac local backend testing
EXPO_PUBLIC_API_BASE_URL=http://127.0.0.1:8000
EXPO_PUBLIC_ENV=development
EXPO_PUBLIC_SUPPORT_EMAIL=support@tomboflight.com

# Phone on same LAN (replace with your Mac IP)
EXPO_PUBLIC_API_BASE_URL=http://192.168.1.50:8000
EXPO_PUBLIC_ENV=development
EXPO_PUBLIC_SUPPORT_EMAIL=support@tomboflight.com
```

## EAS Build Profiles

```bash
# Development build (dev client)
npx eas-cli build --profile development --platform ios
npx eas-cli build --profile development --platform android

# Internal preview build
npx eas-cli build --profile preview --platform ios
npx eas-cli build --profile preview --platform android

# Production build
npx eas-cli build --profile production --platform ios
npx eas-cli build --profile production --platform android
```

## Current mobile scope

- Customer authentication, MFA challenge/enrollment, password reset request/confirmation, and secure session storage.
- Customer-only project, family, tree, certificates, support, billing-summary, settings, privacy, and data-request flows.
- Native portrait, verification-evidence, and permitted Vault upload intake using the existing FastAPI authorization and idempotency contracts.
- Bearer-protected upload preview/download sharing; private storage URLs are never exposed to the app UI.
- Admin tools remain on the web application.

## Notes

- Use Node 22.13 or newer on the 22.x line. EAS builds use Node 22.24.0.
- The hosted API fallback is `https://tomboflight-api.onrender.com`; use a LAN URL only for local backend testing on a physical device.
- Run `npx eas-cli init` once for the connected Expo account before the first EAS build. It adds the project identity to the local app configuration.
- Keep admin tools out of the mobile app.
