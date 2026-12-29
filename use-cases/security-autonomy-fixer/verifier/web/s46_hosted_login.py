"""Scenario 46: real AuthGuard federation, preferences and sign-out through one Gateway."""

from __future__ import annotations

import time

from playwright.sync_api import expect
from util.report import VerificationResult
from verifier.context import BaseVerifier, VerificationContext
from verifier.web import BrowserConsoleVerifier


class E2ES46HostedLoginVerifier(BrowserConsoleVerifier, BaseVerifier):
    scenario_id = "46"
    title = "Hosted Login — Federated Access Management and Business Sign-out"

    def verifier(self, context: VerificationContext) -> VerificationResult:
        return self.execute(self._run_scenario)

    def _run_scenario(self) -> None:
        with self.browser_session(return_path="/dashboard"):
            self.step(
                "UI-46: load real profile remotes and synchronize preferences",
                self._profile,
            )
            self.step(
                "UI-49: enter every management page and return to the workspace",
                self._management,
            )
            self.step(
                "UI-50: recover from a remote entry failure", self._remote_failure
            )
            self.step(
                "UI-47: sign out through AuthGuard on the shared Gateway", self.sign_out
            )
            self.step(
                "UI-48: complete native OIDC with the acceptance password account",
                self.acceptance_password_login,
            )

    def _profile(self) -> None:
        from verifier.infra._authguard import APPLICATION_DISPLAY_NAME

        page = self.browser_page
        expect(page.get_by_test_id("account-application")).to_have_text(
            APPLICATION_DISPLAY_NAME
        )
        expect(page.get_by_test_id("account-brand-logo").first).to_have_attribute(
            "src", "/auth/assets/themes/custom/flowgent.svg"
        )
        entries = page.evaluate(
            "performance.getEntriesByType('resource').map(entry => entry.name)"
        )
        if any("authguard-remoteEntry" in name for name in entries):
            raise AssertionError(
                "AuthGuard remote was fetched before its first activation"
            )
        session_requests = []
        record = (
            lambda request: session_requests.append(request.url)
            if "/auth/session" in request.url
            else None
        )
        page.on("request", record)
        try:
            page.get_by_test_id("account-menu-trigger").click()
            expect(page.get_by_test_id("authguard-menu-language")).to_be_visible(
                timeout=20_000
            )
            expect(
                page.get_by_test_id("authguard-menu-access-management")
            ).to_be_visible()
            page.get_by_test_id("locale-zh_CN").click()
            expect(page.locator("html")).to_have_attribute("lang", "zh-CN")
            expect(page.get_by_test_id("account-menu-trigger")).to_have_attribute(
                "aria-expanded", "true"
            )
            page.get_by_test_id("theme-dark").click()
            expect(page.locator("html")).to_have_attribute("data-theme", "dark")
            page.get_by_test_id("locale-en_US").click()
            page.get_by_test_id("theme-light").click()
            expect(page.locator("html")).to_have_attribute("lang", "en")
            expect(page.locator("html")).to_have_attribute("data-theme", "light")
            page.keyboard.press("Escape")
            expect(page.get_by_test_id("account-menu-trigger")).to_be_focused()
            expect(page.get_by_test_id("account-menu-trigger")).to_have_attribute(
                "aria-expanded", "false"
            )
        finally:
            page.remove_listener("request", record)
        if session_requests:
            raise AssertionError(
                "Profile preference remotes unexpectedly fetched a session"
            )
        self.screenshot("UI-46", "real federated profile preferences")
        original = page.url
        page.get_by_test_id("account-menu-trigger").click()
        page.get_by_test_id("authguard-menu-profile").click()
        expect(page.get_by_test_id("profile-page")).to_be_visible(timeout=20_000)
        expect(page.locator(".utility-bar")).to_have_count(1)
        page.get_by_test_id("authguard-return").click()
        expect(page).to_have_url(original)


    def _management(self) -> None:
        page = self.browser_page
        original = page.url
        initial_style = page.locator(".utility-bar").evaluate(
            "element => [getComputedStyle(element).backgroundColor, getComputedStyle(element).fontFamily]"
        )
        errors = []
        record = lambda error: errors.append(str(error))
        page.on("pageerror", record)
        try:
            page.get_by_role("button", name="Access Management", exact=True).click()
            expect(page.get_by_test_id("authguard-management")).to_be_visible(
                timeout=20_000
            )
            expect(page.locator(".utility-bar")).to_have_count(1)
            expect(page.locator(".global-nav")).to_have_count(0)
            expect(page.locator(".authguard-management-sidebar")).to_have_count(1)
            if (
                page.locator(".utility-bar").evaluate(
                    "element => [getComputedStyle(element).backgroundColor, getComputedStyle(element).fontFamily]"
                )
                != initial_style
            ):
                raise AssertionError("The remote changed host header styles")
            for module in ("overview", "policy", "principals", "accountSecurity"):
                started = time.monotonic()
                page.get_by_test_id(f"authguard-nav-{module}").click()
                expect(
                    page.get_by_test_id(f"authguard-nav-{module}")
                ).to_have_attribute("aria-current", "page")
                expect(page.get_by_test_id("authguard-return")).to_be_visible()
                expect(
                    page.locator(".authguard-management-page").get_by_role("status")
                ).to_have_count(0)
                if module == "accountSecurity":
                    expect(
                        page.locator(".authguard-account-security-page")
                    ).to_be_visible(timeout=20_000)
                self.details.append(
                    f"Real remote {module} switch: {(time.monotonic() - started) * 1000:.0f} ms"
                )
                self.screenshot("UI-49", f"real AuthGuard {module} page")
            page.set_viewport_size({"width": 390, "height": 844})
            if page.evaluate("document.documentElement.scrollWidth > innerWidth + 1"):
                raise AssertionError("Access Management overflows a narrow viewport")
            self.screenshot("UI-49", "narrow federated account security")
            page.set_viewport_size({"width": 1440, "height": 1100})
            page.get_by_test_id("authguard-return").click()
            expect(page).to_have_url(original)
            expect(page.locator(".global-nav")).to_have_count(1)
            page.get_by_test_id("account-menu-trigger").click()
            page.get_by_test_id("authguard-menu-access-management").click()
            expect(page.get_by_test_id("authguard-management")).to_be_visible()
            page.reload(wait_until="domcontentloaded")
            expect(page.get_by_test_id("authguard-management")).to_be_visible(
                timeout=20_000
            )
            page.get_by_test_id("authguard-return").click()
            expect(page).to_have_url(original)
            page.go_back(wait_until="domcontentloaded")
            expect(page.get_by_test_id("authguard-management")).to_be_visible()
            page.go_forward(wait_until="domcontentloaded")
            expect(page).to_have_url(original)
        except Exception:
            self.screenshot("UI-49", "federated management failure")
            self.details.append("Federation browser errors: " + "; ".join(errors))
            raise
        finally:
            page.remove_listener("pageerror", record)
        if errors:
            raise AssertionError("Federation browser errors: " + "; ".join(errors))

    def _remote_failure(self) -> None:
        page = self.browser_page.context.new_page()
        try:
            page.route(
                "**/auth/assets/authguard-remoteEntry.js*", lambda route: route.abort()
            )
            page.goto(f"{self.origin}/access-management", wait_until="domcontentloaded")
            expect(page.get_by_role("alert")).to_contain_text(
                "Access Management is temporarily unavailable", timeout=20_000
            )
            page.get_by_role("button", name="Back to workspace", exact=True).click()
            expect(page).to_have_url(f"{self.origin}/dashboard")
            expect(page.locator(".utility-bar")).to_have_count(1)
        finally:
            page.close()

    def deploy(self, context: VerificationContext) -> None:
        pass

    def init(self, context: VerificationContext) -> None:
        pass
