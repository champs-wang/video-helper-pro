"use client";

import { useState, useEffect, useRef } from "react";
import { useTranslations } from "next-intl";
import { toast } from "sonner";
import { SettingsForm } from "@/components/features/settings/SettingsForm";
import { AsrSettingsSection } from "@/components/features/settings/AsrSettingsSection";
import { useAppSettings, useUpdateAppSettings } from "@/lib/api/settingsQueries";
import type { UpdateAppSettingsRequest } from "@/lib/contracts/settingsTypes";

function GeneralSettingsSection() {
    const t = useTranslations("Settings");

    // ── Auto-launch ──
    const [autoLaunch, setAutoLaunch] = useState(false);
    const AUTO_LAUNCH_KEY = "autoLaunchEnabled";

    useEffect(() => {
        if (typeof window !== "undefined") {
            if (window.electronAPI?.getAutoLaunch) {
                window.electronAPI.getAutoLaunch().then(setAutoLaunch).catch(() => {});
            } else {
                const stored = localStorage.getItem(AUTO_LAUNCH_KEY);
                if (stored !== null) {
                    setAutoLaunch(stored === "true");
                }
            }
        }
    }, []);

    const handleToggleAutoLaunch = async (enabled: boolean) => {
        setAutoLaunch(enabled);
        if (window.electronAPI?.setAutoLaunch) {
            try {
                const result = await window.electronAPI.setAutoLaunch(enabled);
                if (!result) {
                    setAutoLaunch(!enabled);
                    toast.error("开机自启设置失败");
                } else {
                    toast.success(enabled ? "已开启开机自启" : "已关闭开机自启");
                }
            } catch {
                setAutoLaunch(!enabled);
                toast.error("开机自启设置失败");
            }
        } else {
            localStorage.setItem(AUTO_LAUNCH_KEY, String(enabled));
            toast.info("仅在桌面端生效");
        }
    };

    const handleBrowseFolder = async (setter: (path: string) => void, inputRef: React.RefObject<HTMLInputElement | null>) => {
        if (window.electronAPI?.selectFolder) {
            const result = await window.electronAPI.selectFolder();
            if (result) setter(result);
        } else {
            inputRef.current?.focus();
            inputRef.current?.select();
        }
    };

    // ── Obsidian settings ──
    const { data: appSettings, isLoading: appLoading, isError: appError } = useAppSettings();
    const updateAppSettings = useUpdateAppSettings();

    const [obsidianPath, setObsidianPath] = useState("");
    const obsidianInputRef = useRef<HTMLInputElement>(null);

    useEffect(() => {
        if (appSettings) {
            setObsidianPath(appSettings.obsidianVaultPath || "");
        }
    }, [appSettings]);

    const handleSaveAppSettings = async () => {
        const payload: UpdateAppSettingsRequest = {};
        if (obsidianPath !== appSettings?.obsidianVaultPath) payload.obsidianVaultPath = obsidianPath || null;

        if (Object.keys(payload).length === 0) {
            toast.info("没有需要保存的更改");
            return;
        }

        try {
            await updateAppSettings.mutateAsync(payload);
            toast.success("应用设置已保存");
        } catch (e) {
            toast.error("保存失败：" + String(e));
        }
    };

    return (
        <div className="space-y-6">
            {/* Auto-launch toggle */}
            <div className="bg-white rounded-2xl border border-stone-200 shadow-sm p-6">
                <div className="flex items-center justify-between">
                    <div>
                        <label className="text-sm font-medium text-stone-800">开机自启</label>
                        <p className="text-xs text-stone-500 mt-1">启动应用时自动运行</p>
                    </div>
                    <button
                        type="button"
                        role="switch"
                        aria-checked={autoLaunch}
                        onClick={() => handleToggleAutoLaunch(!autoLaunch)}
                        className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors ${
                            autoLaunch ? "bg-stone-800" : "bg-stone-300"
                        }`}
                    >
                        <span
                            className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                                autoLaunch ? "translate-x-6" : "translate-x-1"
                            }`}
                        />
                    </button>
                </div>
            </div>

            {/* Obsidian settings */}
            <div className="bg-white rounded-2xl border border-stone-200 shadow-sm p-6 space-y-4">
                {appLoading ? (
                    <p className="text-sm text-stone-500">加载中...</p>
                ) : appError ? (
                    <p className="text-sm text-red-600">加载失败</p>
                ) : (
                    <>
                        <div className="space-y-2">
                            <label className="block text-sm font-medium text-stone-700">
                                Obsidian 仓库路径
                            </label>
                            <div className="flex gap-2">
                                <input
                                    ref={obsidianInputRef}
                                    type="text"
                                    value={obsidianPath}
                                    onChange={(e) => setObsidianPath(e.target.value)}
                                    placeholder="例如：C:\Users\用户名\Documents\Obsidian Vault"
                                    className="flex-1 rounded-lg border border-stone-200 bg-white px-4 py-2.5 text-sm text-stone-900 placeholder-stone-400 focus:border-stone-500 focus:outline-none focus:ring-2 focus:ring-stone-200"
                                />
                                <button
                                    type="button"
                                    onClick={() => handleBrowseFolder(setObsidianPath, obsidianInputRef)}
                                    className="shrink-0 rounded-lg bg-stone-100 border border-stone-200 px-4 py-2.5 text-sm text-stone-600 hover:bg-stone-200 hover:text-stone-800 transition-colors"
                                >
                                    浏览
                                </button>
                            </div>
                        </div>

                        <div className="flex items-center gap-3 pt-2">
                            <button
                                type="button"
                                onClick={handleSaveAppSettings}
                                disabled={updateAppSettings.isPending}
                                className="px-4 py-2 rounded-lg bg-stone-900 text-white text-sm disabled:opacity-50"
                            >
                                {updateAppSettings.isPending ? "保存中..." : "保存"}
                            </button>
                            {updateAppSettings.isSuccess && (
                                <span className="text-sm text-green-600">已保存</span>
                            )}
                        </div>
                    </>
                )}
            </div>
        </div>
    );
}

export default function SettingsPage() {
    const t = useTranslations("Settings");

    return (
        <main className="p-6 sm:p-10 xl:p-12 max-w-3xl xl:max-w-5xl mx-auto space-y-8 xl:space-y-10">
            <h1 className="text-2xl md:text-3xl xl:text-4xl font-bold mb-6 xl:mb-8">{t("title")}</h1>

            <div className="mb-8 xl:mb-12">
                <h2 className="text-lg md:text-xl xl:text-2xl font-semibold mb-3 xl:mb-4">通用设置</h2>
                <p className="text-sm xl:text-base text-stone-600 mb-6 xl:mb-8">
                    应用通用配置项，包括开机自启、Obsidian 仓库路径等
                </p>
                <GeneralSettingsSection />
            </div>

            <div className="mb-8 xl:mb-12">
                <h2 className="text-lg md:text-xl xl:text-2xl font-semibold mb-3 xl:mb-4">{t("modelConfig")}</h2>
                <p className="text-sm xl:text-base text-stone-600 mb-6 xl:mb-8">
                    {t("modelConfigDesc")}
                </p>
                <SettingsForm />
            </div>

            <div className="mb-8 xl:mb-12">
                <h2 className="text-lg md:text-xl xl:text-2xl font-semibold mb-3 xl:mb-4">{t("asr.title")}</h2>
                <AsrSettingsSection />
            </div>
        </main>
    );
}
