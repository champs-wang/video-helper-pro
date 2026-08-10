import { apiFetch } from "./apiClient";
import { endpoints } from "./endpoints";
import type { SettingsResponse, UpdateSettingsRequest } from "../contracts/settingsTypes";
import type { AppSettings, UpdateAppSettingsRequest } from "../contracts/settingsTypes";
import { config } from "../config";

export async function fetchSettings(): Promise<SettingsResponse> {
    const url = `${config.apiBaseUrl}${endpoints.settingsAnalyze()}`;
    return apiFetch<SettingsResponse>(url);
}

export async function updateSettings(settings: UpdateSettingsRequest): Promise<SettingsResponse> {
    const url = `${config.apiBaseUrl}${endpoints.settingsAnalyze()}`;
    return apiFetch<SettingsResponse>(url, {
        method: "PUT",
        headers: {
            "Content-Type": "application/json",
        },
        body: JSON.stringify(settings),
    });
}

export async function fetchAppSettings(): Promise<AppSettings> {
    const url = `${config.apiBaseUrl}${endpoints.appSettings()}`;
    return apiFetch<AppSettings>(url);
}

export async function updateAppSettings(data: UpdateAppSettingsRequest): Promise<{ ok: boolean }> {
    const url = `${config.apiBaseUrl}${endpoints.appSettings()}`;
    return apiFetch<{ ok: boolean }>(url, {
        method: "PUT",
        headers: {
            "Content-Type": "application/json",
        },
        body: JSON.stringify(data),
    });
}
