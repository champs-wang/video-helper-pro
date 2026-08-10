import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { queryKeys } from "./queryKeys";
import { fetchSettings, updateSettings, fetchAppSettings, updateAppSettings } from "./settingsApi";

export function useSettings() {
    return useQuery({
        queryKey: queryKeys.settings,
        queryFn: fetchSettings,
    });
}

export function useUpdateSettings() {
    const queryClient = useQueryClient();

    return useMutation({
        mutationFn: updateSettings,
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: queryKeys.settings });
        },
    });
}

export function useAppSettings() {
    return useQuery({
        queryKey: queryKeys.appSettings,
        queryFn: fetchAppSettings,
    });
}

export function useUpdateAppSettings() {
    const queryClient = useQueryClient();

    return useMutation({
        mutationFn: updateAppSettings,
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: queryKeys.appSettings });
        },
    });
}
