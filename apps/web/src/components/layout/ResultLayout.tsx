"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import { ReactNode } from "react";
import { Trash2 } from "lucide-react";

type ResultLayoutProps = {
    children: ReactNode;
    className?: string;
    onDelete?: () => Promise<void>;
};

export function ResultLayout({ children, className = "", onDelete }: ResultLayoutProps) {
    const t = useTranslations("Results");
    const [isDeleting, setIsDeleting] = useState(false);

    const handleDelete = async () => {
        if (!onDelete) return;
        const confirmed = window.confirm(t("deleteConfirmMessage"));
        if (!confirmed) return;
        setIsDeleting(true);
        try {
            await onDelete();
        } finally {
            setIsDeleting(false);
        }
    };

    return (
        <div className={`min-h-screen bg-[#FDFBF7] ${className}`}>
            {/* Header */}
            <header className="bg-white border-b border-stone-200 px-6 py-4">
                <div className="w-full mx-auto flex items-center justify-between">
                    <h1 className="text-2xl font-bold tracking-tight text-stone-900">
                        {t("pageTitle")}
                    </h1>
                    <div className="flex items-center gap-3">
                        {onDelete && (
                            <button
                                onClick={handleDelete}
                                disabled={isDeleting}
                                className="px-4 py-2 text-sm font-medium text-red-700 bg-red-50 hover:bg-red-100 border border-red-200 rounded-lg transition-colors disabled:opacity-50 flex items-center gap-2"
                            >
                                <Trash2 className="w-4 h-4" />
                                {isDeleting ? t("deleting") : t("delete")}
                            </button>
                        )}
                    </div>
                </div>
            </header>

            {/* Main Content */}
            <main className="w-full mx-auto px-6 py-6">
                {children}
            </main>
        </div>
    );
}
