import { test, expect, type Page } from '@playwright/test';

const SUCCESS_RESPONSE = {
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
  detected_platform: 'gmail',
  detected_relationship: 'colleague',
  detected_language: 'english',
  detected_tone: 'professional',
};

const CLARIFICATION_RESPONSE = {
  platform: 'whatsapp',
  relationship: null,
  language: 'english',
  tone: null,
  purpose: null,
  needs_clarification: true,
  missing_fields: ['relationship'],
  question: 'Who is the recipient?',
};

async function waitForInteractiveForm(page: Page) {
  const additionalContextButton = page.getByRole('button', {
    name: /Additional Context/,
  });
  await expect(async () => {
    if (!(await page.getByLabel('Language').isVisible())) {
      await additionalContextButton.click();
    }
    await expect(page.getByLabel('Language')).toBeVisible({ timeout: 1000 });
  }).toPass({ timeout: 15000 });
  await additionalContextButton.click();
  await expect(page.getByLabel('Language')).toBeHidden();
}

async function fillRawMessage(page: Page, message: string) {
  const rawMessageInput = page.getByLabel('Raw Message');
  await rawMessageInput.fill(message);
  await expect(rawMessageInput).toHaveValue(message);
}

test.describe('MessagePilot Message Generation', () => {
  test.beforeEach(async ({ page }) => {
    await page.route(
      'https://challenges.cloudflare.com/turnstile/v0/api.js*',
      async (route) => {
        await route.fulfill({
          status: 200,
          contentType: 'application/javascript',
          body: 'window.turnstile = { render: function() { return "mock"; }, reset: function() {}, remove: function() {} };',
        });
      }
    );
    await page.route('**/api/v1/me/quota', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          role: 'guest',
          limit: 5,
          used: 0,
          remaining: 5,
          reset_at: '2026-11-30T00:00:00Z',
        }),
      });
    });
  });

  test('should show client-side validation error for short message without calling API', async ({
    page,
  }) => {
    let apiCallCount = 0;

    await page.route('**/api/v1/generate-message', async (route) => {
      apiCallCount += 1;
      await route.abort();
    });

    await page.goto('/');
    await waitForInteractiveForm(page);

    await fillRawMessage(page, 'Hi!');
    await page.getByRole('button', { name: /Generate/ }).last().click();

    await expect(
      page.getByText('Message must be at least 5 characters')
    ).toBeVisible();
    expect(apiCallCount).toBe(0);
  });

  test('should generate message variants successfully with mocked API', async ({
    page,
  }) => {
    let capturedPayload: Record<string, unknown> | null = null;

    await page.route('**/api/v1/generate-message', async (route) => {
      if (route.request().method() === 'POST') {
        capturedPayload = route.request().postDataJSON() as Record<
          string,
          unknown
        >;
      }

      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(SUCCESS_RESPONSE),
      });
    });

    await page.goto('/');
    await waitForInteractiveForm(page);

    await fillRawMessage(page, 'Can we meet tomorrow at 10 AM to discuss?');
    await page.getByLabel('Target Platform').selectOption('gmail');
    await page.getByRole('button', { name: /Generate/ }).last().click();

    await expect(
      page.getByText('Messages Generated Successfully!')
    ).toBeVisible();

    await expect(
      page.getByRole('button', { name: /^Copy .* variant$/ })
    ).toHaveCount(3);

    for (const variant of SUCCESS_RESPONSE.messages) {
      const card = page.locator('article').filter({
        has: page.getByRole('button', {
          name: `Copy ${variant.style} variant`,
        }),
      });
      await expect(card).toBeVisible();
      await expect(card.getByText(variant.style, { exact: true })).toBeVisible();
      await expect(card.getByText(variant.text)).toBeVisible();
    }

    expect(capturedPayload).toMatchObject({
      message: 'Can we meet tomorrow at 10 AM to discuss?',
      platform: 'gmail',
    });
  });

  test('should handle clarification workflow and complete generation', async ({
    page,
  }) => {
    let callCount = 0;

    await page.route('**/api/v1/generate-message', async (route) => {
      callCount += 1;

      if (callCount === 1) {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(CLARIFICATION_RESPONSE),
        });
        return;
      }

      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(SUCCESS_RESPONSE),
      });
    });

    await page.goto('/');
    await waitForInteractiveForm(page);

    await fillRawMessage(page, 'Can we meet tomorrow at 10 AM to discuss?');
    await page.getByRole('button', { name: /Generate/ }).last().click();

    const clarificationRegion = page.getByRole('region', {
      name: 'Clarification Needed',
    });
    await expect(clarificationRegion).toBeVisible();
    await expect(
      clarificationRegion.getByText('Who is the recipient?')
    ).toBeVisible();

    const continueButton = clarificationRegion.getByRole('button', {
      name: /Continue Generation/,
    });
    await expect(continueButton).toBeDisabled();

    await clarificationRegion
      .getByRole('button', { name: 'Colleague', exact: true })
      .click();
    await expect(continueButton).toBeEnabled();

    await continueButton.click();

    await expect(
      page.getByText('Messages Generated Successfully!')
    ).toBeVisible();
    for (const variant of SUCCESS_RESPONSE.messages) {
      await expect(page.getByText(variant.text)).toBeVisible();
    }
    expect(callCount).toBe(2);
  });

  test('should display API error and succeed on retry', async ({ page }) => {
    let callCount = 0;

    await page.route('**/api/v1/generate-message', async (route) => {
      callCount += 1;

      if (callCount === 1) {
        await route.fulfill({
          status: 500,
          contentType: 'application/json',
          body: JSON.stringify({
            success: false,
            error: 'Internal server error.',
          }),
        });
        return;
      }

      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(SUCCESS_RESPONSE),
      });
    });

    await page.goto('/');
    await waitForInteractiveForm(page);

    await fillRawMessage(page, 'Can we meet tomorrow at 10 AM to discuss?');
    await page.getByRole('button', { name: /Generate/ }).last().click();

    await expect(page.getByText('Generation Error')).toBeVisible();
    await expect(page.getByText('Internal server error.')).toBeVisible();

    const retryButton = page.getByRole('button', { name: 'Retry' });
    await expect(retryButton).toBeVisible();

    await retryButton.click();

    await expect(
      page.getByText('Messages Generated Successfully!')
    ).toBeVisible();
    for (const variant of SUCCESS_RESPONSE.messages) {
      await expect(page.getByText(variant.text)).toBeVisible();
    }
    expect(callCount).toBe(2);
  });
});
