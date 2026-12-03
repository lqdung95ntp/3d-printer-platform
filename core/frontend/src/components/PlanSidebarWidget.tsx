import { Zap, Crown } from "lucide-react";
import { useTranslation } from "react-i18next";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import { useProLicense } from "../contexts/ProLicenseContext";

interface PlanSidebarWidgetProps {
	isExpanded: boolean;
}

export function PlanSidebarWidget({ isExpanded }: PlanSidebarWidgetProps) {
	const { t } = useTranslation();
	const { isPro, isTrial, planName, maxPrinters, openUpgradeModal } =
		useProLicense();

	const { data: settings } = useQuery({
		queryKey: ["settings"],
		queryFn: api.getSettings,
		staleTime: 60 * 1000,
	});

	const { data: printers } = useQuery({
		queryKey: ["printers"],
		queryFn: api.getPrinters,
		staleTime: 60 * 1000,
	});

	const printerCount = printers?.length || 1;
	const isVND = (settings?.currency || "USD").toUpperCase() === "VND";
	const isSolo = maxPrinters <= 1 && !isTrial;

	// Dynamic target plan & price based on current fleet size
	let targetPlanName = "Hobby";
	let priceDisplay = isVND ? "149k" : "$9.99";
	if (printerCount > 10) {
		targetPlanName = "Farm Pro";
		priceDisplay = isVND ? "799k" : "$39.99";
	} else if (printerCount > 5) {
		targetPlanName = "Farm Lite";
		priceDisplay = isVND ? "399k" : "$19.99";
	}

	const upgradeButtonText =
		printerCount <= 1
			? t("upgradeModal.widget.upgradeMultiPrinters", {
					price: priceDisplay,
				})
			: t("upgradeModal.widget.upgradeTargetPlan", {
					plan: targetPlanName,
					price: priceDisplay,
					defaultValue: `Nâng cấp ${targetPlanName} (${priceDisplay})`,
				});

	const planShortName = isTrial
		? t("upgradeModal.widget.trial7Day")
		: planName.includes("Hobby")
			? t("upgradeModal.widget.hobbyPro")
			: planName.includes("Farm Lite")
				? t("upgradeModal.widget.farmLite", "Farm Lite")
				: planName.includes("Farm Max") || planName.includes("Farm Pro")
					? t("upgradeModal.widget.farmPro")
					: planName.includes("Enterprise")
						? t("upgradeModal.widget.enterprise")
						: isSolo
							? t("upgradeModal.widget.solo", "Solo (Free)")
							: t("upgradeModal.widget.beePro");

	const printerQuota =
		maxPrinters === -1
			? t("upgradeModal.widget.unlimited")
			: maxPrinters === 1
				? t("upgradeModal.widget.onePrinter")
				: t("upgradeModal.widget.printersQuota", {
						count: maxPrinters,
					});

	if (!isExpanded) {
		return (
			<div className="flex justify-center p-2">
				<button
					type="button"
					onClick={() => openUpgradeModal()}
					title={t("upgradeModal.widget.currentPlanTitle", {
						plan: planName,
					})}
					className="p-2.5 rounded-xl bg-gradient-to-tr from-amber-500/20 to-orange-500/20 hover:from-amber-500/30 hover:to-orange-500/30 border border-amber-500/40 text-amber-300 transition-all hover:scale-105 active:scale-95 shadow-md group relative"
				>
					{isPro ? (
						<Crown className="w-5 h-5 text-amber-400 fill-amber-400" />
					) : (
						<Zap className="w-5 h-5 text-amber-400 fill-amber-400 animate-pulse" />
					)}
					<span className="sr-only">
						{t("upgradeModal.widget.upgradeToProSr")}
					</span>
				</button>
			</div>
		);
	}

	return (
		<div className="mx-2 mb-2 p-2.5 rounded-xl bg-gradient-to-br from-bambu-dark to-bambu-dark-secondary border border-bambu-dark-tertiary/70 shadow-sm text-left">
			<div className="flex items-center justify-between gap-2 mb-2">
				<div className="flex items-center gap-2 min-w-0">
					<div
						className={`w-7 h-7 rounded-lg flex items-center justify-center shrink-0 ${
							isPro
								? "bg-bambu-green/15 text-bambu-green border border-bambu-green/30"
								: "bg-amber-500/10 text-amber-400 border border-amber-500/20"
						}`}
					>
						{isPro ? (
							<Crown className="w-4 h-4 fill-current" />
						) : (
							<Zap className="w-4 h-4 fill-current" />
						)}
					</div>
					<div className="min-w-0">
						<div className="text-xs font-bold text-white truncate flex items-center gap-1.5">
							<span>{planShortName}</span>
							{isPro && (
								<span className="w-1.5 h-1.5 rounded-full bg-bambu-green animate-pulse shrink-0" />
							)}
						</div>
						<div className="text-[11px] text-bambu-gray truncate">
							{printerQuota}
						</div>
					</div>
				</div>
			</div>

			<button
				type="button"
				onClick={() => openUpgradeModal()}
				className={`w-full py-1.5 px-2.5 rounded-lg text-xs font-bold transition-all flex items-center justify-center gap-1.5 shadow-sm ${
					!isSolo
						? "bg-bambu-dark-tertiary hover:bg-bambu-gray/20 text-bambu-gray hover:text-white border border-bambu-dark-tertiary"
						: "bg-gradient-to-r from-amber-500 to-orange-500 hover:from-amber-400 hover:to-orange-400 text-black shadow-amber-500/10"
				}`}
			>
				<span>
					{!isSolo
						? t("upgradeModal.widget.manageLicense")
						: upgradeButtonText}
				</span>
			</button>
		</div>
	);
}
