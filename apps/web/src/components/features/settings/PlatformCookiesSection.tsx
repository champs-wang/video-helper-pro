"use client";

import { useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { toast } from "sonner";
import {
    usePlatformCookies,
    useUploadPlatformCookie,
    useDeletePlatformCookie,
    useExtractPlatformCookie,
} from "@/lib/api/cookiesQueries";
import type { PlatformCookieStatus } from "@/lib/api/cookiesApi";

function StatusBadge({ configured }: { configured: boolean }) {
    const t = useTranslations("Settings");
    return configured ? (
        <span className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-xs font-medium bg-emerald-50 text-emerald-700 border border-emerald-200">
            <svg className="w-3 h-3" fill="currentColor" viewBox="0 0 20 20">
                <path
                    fillRule="evenodd"
                    d="M10 18a8 8 0 100-16 8 8 0 000 16zm3.707-9.293a1 1 0 00-1.414-1.414L9 10.586 7.707 9.293a1 1 0 00-1.414 1.414l2 2a1 1 0 001.414 0l4-4z"
                    clipRule="evenodd"
                />
            </svg>
            {configured ? t("configured") : t("notConfigured")}
        </span>
    ) : (
        <span className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-xs font-medium bg-stone-100 text-stone-500 border border-stone-200">
            <svg className="w-3 h-3" fill="currentColor" viewBox="0 0 20 20">
                <path
                    fillRule="evenodd"
                    d="M10 18a8 8 0 100-16 8 8 0 000 16zM8.707 7.293a1 1 0 00-1.414 1.414L8.586 10l-1.293 1.293a1 1 0 101.414 1.414L10 11.414l1.293 1.293a1 1 0 001.414-1.414L11.414 10l1.293-1.293a1 1 0 00-1.414-1.414L10 8.586 8.707 7.293z"
                    clipRule="evenodd"
                />
            </svg>
            {t("notConfigured")}
        </span>
    );
}

export function PlatformCookiesSection() {
    const t = useTranslations("Settings");
    const { data, isLoading, error } = usePlatformCookies();
    const uploadMutation = useUploadPlatformCookie();
    const deleteMutation = useDeletePlatformCookie();
    const extractMutation = useExtractPlatformCookie();

    const [extracting, setExtracting] = useState<string | null>(null);
    const fileInputRefs = useRef<Record<string, HTMLInputElement | null>>({});

    const handleUpload = (platform: string, file: File) => {
        uploadMutation.mutate({ platform, file }, {
            onSuccess: () => toast.success(t("platformCookiesUploadSuccess", { platform })),
            onError: () => toast.error(t("platformCookiesUploadFail", { platform })),
        });
    };

    const handleDelete = (platform: string) => {
        deleteMutation.mutate(platform, {
            onSuccess: () => toast.success(t("platformCookiesDeleteSuccess", { platform })),
            onError: () => toast.error(t("platformCookiesDeleteFail", { platform })),
        });
    };

    const handleExtract = (platform: string) => {
        setExtracting(platform);
        extractMutation.mutate(platform, {
            onSuccess: () => {
                toast.success(t("platformCookiesExtractSuccess", { platform }));
                setExtracting(null);
            },
            onError: () => {
                toast.error(t("platformCookiesExtractFail", { platform }));
                setExtracting(null);
            },
        });
    };

    if (isLoading) {
        return (
            <div>
                <h3 className="text-sm xl:text-lg font-semibold text-stone-500 uppercase tracking-wider mb-4 xl:mb-5">
                    {t("platformCookiesTitle")}
                </h3>
                <p className="text-sm text-stone-400 animate-pulse">{t("loading")}</p>
            </div>
        );
    }

    if (error) {
        return (
            <div>
                <h3 className="text-sm xl:text-lg font-semibold text-stone-500 uppercase tracking-wider mb-4 xl:mb-5">
                    {t("platformCookiesTitle")}
                </h3>
                <p className="text-sm text-red-500">{t("platformCookiesLoadError")}</p>
            </div>
        );
    }

    const platforms = data?.platforms ?? [];

    return (
        <div>
            <h3 className="text-sm xl:text-lg font-semibold text-stone-500 uppercase tracking-wider mb-4 xl:mb-5">
                {t("platformCookiesTitle")}
            </h3>
            <p className="text-sm text-stone-500 mb-4">{t("platformCookiesDesc")}</p>
            <div className="space-y-3">
                {platforms.map((plat: PlatformCookieStatus) => (
                    <div
                        key={plat.platform}
                        className="flex items-center justify-between gap-4 p-4 bg-white border border-stone-200 rounded-xl"
                    >
                        <div className="flex items-center gap-3 min-w-0">
                            <span className="font-semibold text-stone-900 text-sm whitespace-nowrap">
                                {plat.displayName}
                            </span>
                            <StatusBadge configured={plat.hasFile} />
                            {plat.fileName && (
                                <span className="text-xs text-stone-400 truncate hidden sm:inline">
                                    {plat.fileName}
                                </span>
                            )}
                        </div>
                        <div className="flex items-center gap-2 shrink-0">
                            <input
                                type="file"
                                accept=".txt"
                                className="hidden"
                                ref={(el) => { fileInputRefs.current[plat.platform] = el; }}
                                onChange={(e) => {
                                    const f = e.target.files?.[0];
                                    if (f) handleUpload(plat.platform, f);
                                    e.target.value = "";
                                }}
                            />
                            <button
                                onClick={() => fileInputRefs.current[plat.platform]?.click()}
                                disabled={uploadMutation.isPending}
                                className="px-3 py-1.5 text-xs font-medium rounded-lg border border-stone-300 text-stone-700 hover:bg-stone-50 transition-colors disabled:opacity-50"
                            >
                                {t("platformCookiesUploadBtn")}
                            </button>
                            <button
                                onClick={() => handleExtract(plat.platform)}
                                disabled={extracting === plat.platform || extractMutation.isPending}
                                className="px-3 py-1.5 text-xs font-medium rounded-lg border border-blue-300 text-blue-700 hover:bg-blue-50 transition-colors disabled:opacity-50"
                            >
                                {extracting === plat.platform ? t("platformCookiesExtracting") : t("platformCookiesExtractBtn")}
                            </button>
                            {plat.hasFile && (
                                <button
                                    onClick={() => handleDelete(plat.platform)}
                                    disabled={deleteMutation.isPending}
                                    className="px-3 py-1.5 text-xs font-medium rounded-lg border border-red-200 text-red-600 hover:bg-red-50 transition-colors disabled:opacity-50"
                                >
                                    {t("platformCookiesDeleteBtn")}
                                </button>
                            )}
                        </div>
                    </div>
                ))}
            </div>
        </div>
    );
}
