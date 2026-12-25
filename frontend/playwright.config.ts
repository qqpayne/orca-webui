import { defineConfig } from '@playwright/test'

export default defineConfig({
  testDir: '../tests/e2e',
  use: {
    baseURL: process.env.ORCA_TEST_ORIGIN ?? 'https://localhost',
    ignoreHTTPSErrors: process.env.ORCA_TEST_ALLOW_SELF_SIGNED === "1",
    trace: 'retain-on-failure',
  },
})
