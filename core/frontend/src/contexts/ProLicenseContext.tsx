import { createContext, useContext, useState, type ReactNode } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import {
	fetchProStatus,
	activateLicenseKey,
	activateTrialLicense,
	type ProStatusResponse,
} from "../api/beePro";
import { api } from "../api/client";
import { useToast } from "./ToastContext";

interface ProLicenseContextType {
	proStatus: ProStatusResponse | undefined;
	isLoading: boolean;
	isPro: boolean;
	isTrial: boolean;
	planName: string;
	maxPrinters: number;
	expiresAt: number;
	openUpgradeModal: (featureName?: string) => void;
	closeUpgradeModal: () => void;
	isUpgradeModalOpen: boolean;
	selectedFeature: string | null;
	activateKey: (key: string) => Promise<boolean>;
	isActivating: boolean;
	activateTrial: () => Promise<boolean>;
	isActivatingTrial: boolean;
}

const ProLicenseContext = createContext<ProLicenseContextType | undefined>(
	undefined,
);

export function ProLicenseProvider({ children }: { children: ReactNode }) {
	const queryClient = useQueryClient();
	const { showToast } = useToast();
	const [isUpgradeModalOpen, setIsUpgradeModalOpen] = useState(false);
	const [selectedFeature, setSelectedFeature] = useState<string | null>(null);

	const { data: proStatus, isLoading } = useQuery({
		queryKey: ["proStatus"],
		queryFn: fetchProStatus,
		staleTime: 60 * 1000,
	});

	const { data: fleetPrinters } = useQuery({
		queryKey: ["printers"],
		queryFn: api.getPrinters,
		staleTime: 30 * 1000,
	});

	const activateMutation = useMutation({
		mutationFn: activateLicenseKey,
		onSuccess: (data) => {
			showToast(
				data.message || "Pro license activated successfully!",
				"success",
			);
			queryClient.invalidateQueries({ queryKey: ["proStatus"] });
			setIsUpgradeModalOpen(false);
		},
		onError: (err: Error) => {
			showToast(err.message || "Failed to activate license key", "error");
		},
	});

	const trialMutation = useMutation({
		mutationFn: () => activateTrialLicense(),
		onSuccess: (data) => {
			showToast(
				data.message || "Successfully activated 7-day free trial!",
				"success",
			);
			queryClient.invalidateQueries({ queryKey: ["proStatus"] });
			setIsUpgradeModalOpen(false);
		},
		onError: (err: Error) => {
			showToast(err.message || "Failed to activate trial", "error");
		},
	});

	const license = proStatus?.license;
	const sidecarOffline =
		!proStatus ||
		!proStatus.sidecar_version ||
		proStatus.sidecar_version.toLowerCase() === "offline";
	const plan = license?.plan?.toLowerCase() || "community";
	const isActive = license?.is_active ?? false;
	const maxPrinters = license?.max_printers ?? 0;
	const printerCount = Array.isArray(fleetPrinters) ? fleetPrinters.length : 0;
	const exceedsFleetQuota = maxPrinters > 0 && printerCount > maxPrinters;

	const isPro =
		!sidecarOffline &&
		isActive &&
		plan !== "expired" &&
		plan !== "community" &&
		!exceedsFleetQuota;
	const isTrial = plan.includes("trial");
	const expiresAt = license?.expires_at ?? 0;

	// Human readable plan name in English
	let planName = "Community (Core)";
	if (plan === "solo") planName = "Solo (1 printer - Free Lifetime)";
	else if (plan === "hobby") planName = "Hobby (2–5 printers)";
	else if (plan === "farm_lite") planName = "Farm Lite (6–10 printers)";
	else if (plan === "farm" || plan === "farm_pro" || plan === "farm_max")
		planName = "Farm Pro (11–30 printers)";
	else if (plan === "enterprise") planName = "Enterprise (> 30 printers)";
	else if (isTrial) planName = "7-Day Pro Trial";
	else if (isPro) planName = "BeE Pro";

	const openUpgradeModal = (featureName?: string) => {
		setSelectedFeature(featureName || null);
		setIsUpgradeModalOpen(true);
	};

	const closeUpgradeModal = () => {
		setIsUpgradeModalOpen(false);
		setSelectedFeature(null);
	};

	const activateKey = async (key: string): Promise<boolean> => {
		try {
			await activateMutation.mutateAsync(key);
			return true;
		} catch {
			return false;
		}
	};

	const activateTrial = async (): Promise<boolean> => {
		try {
			await trialMutation.mutateAsync();
			return true;
		} catch {
			return false;
		}
	};

	return (
		<ProLicenseContext.Provider
			value={{
				proStatus,
				isLoading,
				isPro,
				isTrial,
				planName,
				maxPrinters,
				expiresAt,
				openUpgradeModal,
				closeUpgradeModal,
				isUpgradeModalOpen,
				selectedFeature,
				activateKey,
				isActivating: activateMutation.isPending,
				activateTrial,
				isActivatingTrial: trialMutation.isPending,
			}}
		>
			{children}
		</ProLicenseContext.Provider>
	);
}

const defaultProContext: ProLicenseContextType = {
	proStatus: undefined,
	isLoading: false,
	isPro: false,
	isTrial: false,
	planName: "Beginner (Free)",
	maxPrinters: 1,
	expiresAt: 0,
	openUpgradeModal: () => {},
	closeUpgradeModal: () => {},
	isUpgradeModalOpen: false,
	selectedFeature: null,
	activateKey: async () => false,
	isActivating: false,
	activateTrial: async () => false,
	isActivatingTrial: false,
};

export function useProLicense(): ProLicenseContextType {
	const context = useContext(ProLicenseContext);
	return context || defaultProContext;
}
