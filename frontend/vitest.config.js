import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'

// Unit and component tests only (tests/unit). Playwright owns tests/e2e.
// The VITE_* values are test placeholders: nothing here reaches a network --
// every supabase and fetch call is mocked inside the tests.
export default defineConfig({
  plugins: [react()],
  test: {
    environment: 'jsdom',
    include: ['tests/unit/**/*.test.{js,jsx}'],
    setupFiles: ['tests/unit/setup.js'],
    env: {
      VITE_ML_API_URL: 'http://api.test',
      VITE_SUPABASE_URL: 'http://supabase.test',
      VITE_SUPABASE_ANON_KEY: 'test-anon-key',
    },
  },
})
