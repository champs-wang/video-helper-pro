import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { uploadCookiesFile, getCookiesStatus } from "./cookiesApi";
import {
    getPlatformCookiesList,
    uploadPlatformCookie,
    deletePlatformCookie,
    extractPlatformCookie,
} from "./cookiesApi";

export const COOKIES_STATUS_QUERY_KEY = ["ytdlp", "cookies", "status"];

export function useCookiesStatus() {
    return useQuery({
        queryKey: COOKIES_STATUS_QUERY_KEY,
        queryFn: getCookiesStatus,
        staleTime: 30_000,
    });
}

export function useUploadCookies() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (file: File) => uploadCookiesFile(file),
        onSuccess: () => {
            // Invalidate status so UI refreshes to "configured"
            queryClient.invalidateQueries({ queryKey: COOKIES_STATUS_QUERY_KEY });
        },
    });
}

// ─── Platform Cookies Hooks ──────────────────────────────────────────────────────

export const PLATFORM_COOKIES_QUERY_KEY = ["ytdlp", "cookies", "platforms"];

export function usePlatformCookies() {
    return useQuery({
        queryKey: PLATFORM_COOKIES_QUERY_KEY,
        queryFn: getPlatformCookiesList,
        staleTime: 30_000,
    });
}

export function useUploadPlatformCookie() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: ({ platform, file }: { platform: string; file: File }) =>
            uploadPlatformCookie(platform, file),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: PLATFORM_COOKIES_QUERY_KEY });
        },
    });
}

export function useDeletePlatformCookie() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (platform: string) => deletePlatformCookie(platform),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: PLATFORM_COOKIES_QUERY_KEY });
        },
    });
}

export function useExtractPlatformCookie() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (platform: string) => extractPlatformCookie(platform),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: PLATFORM_COOKIES_QUERY_KEY });
        },
    });
}
