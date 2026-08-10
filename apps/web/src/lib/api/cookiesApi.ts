import { apiFetch } from "./apiClient";
import { endpoints } from "./endpoints";
import { config } from "../config";

export interface CookiesStatusResponse {
    hasFile: boolean;
    fileName: string | null;
    updatedAtMs: number | null;
}

export interface OkResponse {
    ok: boolean;
}

export async function uploadCookiesFile(file: File): Promise<OkResponse> {
    const form = new FormData();
    form.append("file", file);
    const url = `${config.apiBaseUrl}${endpoints.ytdlpCookiesUpload()}`;
    return apiFetch<OkResponse>(url, {
        method: "POST",
        body: form,
    });
}

export async function getCookiesStatus(): Promise<CookiesStatusResponse> {
    const url = `${config.apiBaseUrl}${endpoints.ytdlpCookiesStatus()}`;
    return apiFetch<CookiesStatusResponse>(url);
}

// ─── Platform Cookies ────────────────────────────────────────────────────────────

export interface PlatformCookieStatus {
    platform: string;
    displayName: string;
    hasFile: boolean;
    fileName: string | null;
    updatedAtMs: number | null;
}

export interface PlatformCookiesListResponse {
    platforms: PlatformCookieStatus[];
}

export async function getPlatformCookiesList(): Promise<PlatformCookiesListResponse> {
    const url = `${config.apiBaseUrl}${endpoints.platformCookiesList()}`;
    return apiFetch<PlatformCookiesListResponse>(url);
}

export async function getPlatformCookieStatus(platform: string): Promise<PlatformCookieStatus> {
    const url = `${config.apiBaseUrl}${endpoints.platformCookiesStatus(platform)}`;
    return apiFetch<PlatformCookieStatus>(url);
}

export async function uploadPlatformCookie(platform: string, file: File): Promise<OkResponse> {
    const form = new FormData();
    form.append("file", file);
    const url = `${config.apiBaseUrl}${endpoints.platformCookiesUpload(platform)}`;
    return apiFetch<OkResponse>(url, {
        method: "POST",
        body: form,
    });
}

export async function deletePlatformCookie(platform: string): Promise<OkResponse> {
    const url = `${config.apiBaseUrl}${endpoints.platformCookiesDelete(platform)}`;
    return apiFetch<OkResponse>(url, { method: "DELETE" });
}

export async function extractPlatformCookie(platform: string): Promise<OkResponse> {
    const url = `${config.apiBaseUrl}${endpoints.platformCookiesExtract(platform)}`;
    return apiFetch<OkResponse>(url, { method: "POST" });
}
