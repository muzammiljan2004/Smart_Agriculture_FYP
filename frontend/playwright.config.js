import { defineConfig, devices } from '@playwright/test'

// End-to-end against the Vite dev server with Supabase and ml-service MOCKED in
// the browser (tests/e2e/mocks.js). The VITE_* values below point at hosts that
// do not exist, and real process env overrides .env in Vite, so an unmocked
// request fails instead of ever reaching the live project.
//
// To run against the local test stack instead, set E2E_SUPABASE_URL /
// E2E_SUPABASE_ANON_KEY / E2E_ML_API_URL; the mocks then stay off.
const PORT = 5179
const live = Boolean(process.env.E2E_SUPABASE_URL)

export default defineConfig({
  testDir: 'tests/e2e',
  timeout: 60_000,
  // First load compiles the portal bundle in the dev server; 5 s is not enough cold.
  expect: { timeout: 15_000 },
  retries: process.env.CI ? 1 : 0,
  reporter: [['list']],
  use: { baseURL: `http://127.0.0.1:${PORT}`, trace: 'retain-on-failure' },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
    { name: 'mobile-360', use: { ...devices['Pixel 5'], viewport: { width: 360, height: 760 },
                                 hasTouch: true, isMobile: true } },
  ],
  webServer: {
    command: `npx vite --port ${PORT} --strictPort --host 127.0.0.1`,
    url: `http://127.0.0.1:${PORT}/farmer.html`,
    reuseExistingServer: !process.env.CI,
    timeout: 60_000,
    env: {
      VITE_SUPABASE_URL: live ? process.env.E2E_SUPABASE_URL : 'http://supabase.test',
      VITE_SUPABASE_ANON_KEY: live ? process.env.E2E_SUPABASE_ANON_KEY : 'e2e-anon-key',
      VITE_ML_API_URL: process.env.E2E_ML_API_URL ?? 'http://api.test',
    },
  },
})
