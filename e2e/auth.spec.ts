import { test, expect, type Page } from '@playwright/test';
import { mockBootstrap } from './mock-bootstrap';

const MOCK_ACCESS_TOKEN = 'mock.supabase.access.jwt.token';
const MOCK_REFRESH_TOKEN = 'mock-refresh-token';
const MOCK_USER = {
  id: '00000000-0000-0000-0000-000000000123',
  aud: 'authenticated',
  role: 'authenticated',
  email: 'tester@example.com',
  email_confirmed_at: '2026-11-29T00:00:00Z',
  app_metadata: { provider: 'email' },
  user_metadata: {},
  created_at: '2026-11-29T00:00:00Z',
};

const MOCK_SESSION_RESPONSE = {
  access_token: MOCK_ACCESS_TOKEN,
  token_type: 'bearer',
  expires_in: 3600,
  expires_at: Math.floor(Date.now() / 1000) + 3600,
  refresh_token: MOCK_REFRESH_TOKEN,
  user: MOCK_USER,
};

const MOCK_SUCCESS_GENERATION = {
  original_message: 'Can we meet tomorrow at 10 AM to discuss?',
  messages: [
    {
      style: 'Professional',
      text: 'Hi, could we meet tomorrow at 10 AM to discuss?',
    },
    {
      style: 'Friendly',
      text: 'Hey! Are you free tomorrow at 10 AM to chat?',
    },
    {
      style: 'Short',
      text: 'Meet tomorrow at 10 AM?',
    },
  ],
  detected_platform: 'whatsapp',
  detected_relationship: 'colleague',
  detected_language: 'english',
  detected_tone: 'professional',
};

async function waitForInteractiveForm(page: Page) {
  const additionalContextButton = page.getByRole('button', {
    name: /Additional Context/,
  });
  await additionalContextButton.click();
  await expect(page.getByLabel('Language')).toBeVisible();
  await additionalContextButton.click();
  await expect(page.getByLabel('Language')).toBeHidden();
}

async function fillFieldSafely(
  page: Page,
  label: string,
  value: string,
  exact = false
) {
  const input = page.getByLabel(label, { exact });
  await expect(async () => {
    await input.fill(value);
    await expect(input).toHaveValue(value);
  }).toPass({ timeout: 10000 });
}

test.describe('MessagePilot Frontend Authentication', () => {
  test.beforeEach(async ({ page }) => {
    await mockBootstrap(page);
  });
  test('should login, persist session across reload, send Bearer token to API, and logout', async ({
    page,
  }) => {
    let capturedAuthHeader: string | undefined;

    await page.route('**/auth/v1/token*', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(MOCK_SESSION_RESPONSE),
      });
    });

    await page.route('**/auth/v1/user*', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(MOCK_USER),
      });
    });

    await page.route('**/auth/v1/logout*', async (route) => {
      await route.fulfill({
        status: 204,
        body: '',
      });
    });

    await page.route('**/api/v1/generate-message', async (route) => {
      capturedAuthHeader = route.request().headers()['authorization'];
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(MOCK_SUCCESS_GENERATION),
      });
    });

    // 1. Navigate to login and sign in
    await page.goto('/login');
    await fillFieldSafely(page, 'Email', 'tester@example.com');
    await fillFieldSafely(page, 'Password', 'password123');
    await page.getByRole('button', { name: 'Log in' }).click();

    // 2. Verify redirect to homepage and authenticated navbar state
    await page.waitForURL('**/');
    await expect(page.getByTestId('auth-user-email')).toContainText(
      'tester@example.com'
    );
    await expect(page.getByRole('button', { name: 'Log out' })).toBeVisible();

    // 3. Reload page and verify session persistence
    await page.reload();
    await expect(page.getByTestId('auth-user-email')).toContainText(
      'tester@example.com'
    );

    // 4. Submit message generation and verify Authorization Bearer header is sent
    await waitForInteractiveForm(page);
    const rawMessage = page.getByLabel('Raw Message');
    await rawMessage.fill('Can we meet tomorrow at 10 AM to discuss?');
    await expect(rawMessage).toHaveValue(
      'Can we meet tomorrow at 10 AM to discuss?'
    );
    await page.getByRole('button', { name: /Generate/ }).last().click();

    await expect(
      page.getByText('Messages Generated Successfully!')
    ).toBeVisible();
    expect(capturedAuthHeader).toBe(`Bearer ${MOCK_ACCESS_TOKEN}`);

    // 5. Log out and verify navbar reverts to Log in / Sign up
    await page.getByRole('button', { name: 'Log out' }).click();
    const nav = page.getByRole('navigation', { name: 'Primary navigation' });
    await expect(nav.getByRole('link', { name: 'Log in' })).toBeVisible();
    await expect(nav.getByRole('link', { name: 'Sign up' })).toBeVisible();
  });

  test('should show email confirmation notice on signup', async ({ page }) => {
    await page.route('**/auth/v1/signup*', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          id: MOCK_USER.id,
          email: 'newuser@example.com',
          confirmation_sent_at: '2026-11-29T00:00:00Z',
        }),
      });
    });

    await page.goto('/signup');
    await fillFieldSafely(page, 'Email', 'newuser@example.com');
    await fillFieldSafely(page, 'Password', 'password123', true);
    await fillFieldSafely(page, 'Confirm Password', 'password123');
    await page.getByRole('button', { name: 'Sign up' }).click();

    await expect(page.getByText('Check your email')).toBeVisible();
    await expect(
      page.getByRole('link', { name: 'Go to Log in' })
    ).toBeVisible();
  });
});

