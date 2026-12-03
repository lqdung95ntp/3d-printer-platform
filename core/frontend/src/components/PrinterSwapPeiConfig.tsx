import { useState, useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Loader2, Save, Send, KeyRound, CheckCircle2, ShieldAlert } from "lucide-react";
import { Button } from "./Button";
import { useToast } from "../contexts/ToastContext";
import {
	api,
	type Printer as ClientPrinter,
	type PrinterStatus,
} from "../api/client";
import { fetchPrinterKit } from "../api/beePro";
import { KitActivationModal } from "./KitActivationModal";

export interface PrinterSwapPeiConfigProps {
	printer: ClientPrinter;
	onSave: (autoSwap: boolean, gcode: string) => void;
	isSaving: boolean;
}

export const isBambuA1 = (model?: string | null): boolean => {
	if (!model) return false;
	const m = model.trim().toUpperCase().replace(/[\s-]/g, "");
	return (
		m.includes("A1") ||
		["A1", "BAMBULABA1", "BAMBUA1", "N2S", "A11"].includes(m)
	);
};

export const isSupportedSwapPeiPrinter = (_model?: string | null): boolean => {
	// Support all printers (Bambu A1/A1 Mini/N1/A04, Creality, Anycubic, Elegoo, Sovol, custom bedslingers...)
	// Auto Swap PEI activation is gated per-printer by Hardware Kit Key, not by hardcoded model filter.
	return true;
};

export function PrinterSwapPeiConfig({
	printer,
	onSave,
	isSaving,
}: PrinterSwapPeiConfigProps) {
	const queryClient = useQueryClient();
	const [localAutoSwap, setLocalAutoSwap] = useState(
		printer.auto_swap || false,
	);
	const [isTesting, setIsTesting] = useState(false);
	const [isKitModalOpen, setIsKitModalOpen] = useState(false);

	const { showToast } = useToast();
	const { t } = useTranslation();

	// Fetch real-time printer status
	const { data: status } = useQuery<PrinterStatus>({
		queryKey: ["printerStatus", printer.id],
		queryFn: () => api.getPrinterStatus(printer.id),
		refetchInterval: 5000,
	});

	// Fetch kit key status for this printer
	const { data: kitData, refetch: refetchKit } = useQuery({
		queryKey: ["printerKit", printer.id],
		queryFn: () => fetchPrinterKit(printer.id),
	});

	const hasKit = Boolean(kitData?.has_kit);
	const kitInfo = kitData?.kit;

	const canSwap =
		status?.connected &&
		(status?.state === "IDLE" ||
			status?.state === "FINISH" ||
			status?.state === "FAILED");

	useEffect(() => {
		setLocalAutoSwap(printer.auto_swap || false);
	}, [printer]);

	const hasChanged = localAutoSwap !== (printer.auto_swap || false);

	const handleToggleAutoSwap = (checked: boolean) => {
		if (checked && !hasKit) {
			setIsKitModalOpen(true);
			return;
		}
		setLocalAutoSwap(checked);
	};

	const handleTestSwap = async () => {
		if (!hasKit) {
			setIsKitModalOpen(true);
			return;
		}
		setIsTesting(true);
		try {
			const res = await api.swapPei(printer.id);
			showToast(
				res.message ||
					t(
						"printers.toast.swapPeiTriggered",
						"Swap PEI macro triggered successfully",
					),
				"success",
			);
		} catch (err) {
			const msg =
				err instanceof Error
					? err.message
					: "Failed to trigger test swap";
			showToast(msg, "error");
		} finally {
			setIsTesting(false);
		}
	};

	return (
		<div className="p-4 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg space-y-3">
			<div className="flex justify-between items-center">
				<div>
					<span className="text-sm font-semibold text-white">
						{printer.name}
					</span>
					<span className="text-xs text-bambu-gray ml-2">
						({printer.model || "Unknown Model"})
					</span>
				</div>
			</div>

			{/* Kit Key Status & Activation Banner */}
			{hasKit ? (
				<div className="flex items-center justify-between p-2.5 rounded-lg bg-emerald-500/10 border border-emerald-500/30 text-xs">
					<div className="flex items-center gap-2 text-emerald-400">
						<CheckCircle2 className="w-4 h-4 shrink-0" />
						<span>
							{t("settings.swapPei.kitActiveLabel", "Authentic Kit:")}{" "}
							<strong className="font-mono text-white">{kitInfo?.kit_key}</strong> ({kitInfo?.model})
						</span>
					</div>
					<button
						type="button"
						onClick={() => setIsKitModalOpen(true)}
						className="text-xs text-bambu-gray hover:text-white underline cursor-pointer"
					>
						{t("settings.swapPei.manageKit", "Manage Kit")}
					</button>
				</div>
			) : (
				<div className="flex items-center justify-between p-2.5 rounded-lg bg-amber-500/10 border border-amber-500/30 text-xs">
					<div className="flex items-center gap-2 text-amber-300">
						<ShieldAlert className="w-4 h-4 shrink-0" />
						<span>{t("settings.swapPei.kitNotActivated", "Swap PEI Kit Key not activated")}</span>
					</div>
					<button
						type="button"
						onClick={() => setIsKitModalOpen(true)}
						className="px-2.5 py-1 rounded bg-amber-500 hover:bg-amber-400 text-black font-bold text-xs flex items-center gap-1 shadow-sm transition-all cursor-pointer"
					>
						<KeyRound className="w-3.5 h-3.5" />
						<span>{t("settings.swapPei.activateKitBtn", "Activate Kit Key")}</span>
					</button>
				</div>
			)}

			<div className="flex items-center justify-between">
				<label
					htmlFor={`auto_swap_${printer.id}`}
					className="text-xs text-bambu-gray cursor-pointer select-none flex items-center gap-2"
				>
					<span>{t("settings.swapPei.enableForPrinter", "Enable Auto Swap PEI for this printer")}</span>
				</label>
				<label className="relative inline-flex items-center cursor-pointer">
					<input
						type="checkbox"
						id={`auto_swap_${printer.id}`}
						checked={localAutoSwap}
						onChange={(e) => handleToggleAutoSwap(e.target.checked)}
						className="sr-only peer"
					/>
					<div className="w-11 h-6 bg-bambu-dark-tertiary peer-focus:outline-none rounded-full peer peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[2px] after:left-[2px] after:bg-white after:rounded-full after:h-5 after:w-5 after:transition-all peer-checked:bg-bambu-green"></div>
				</label>
			</div>

			<KitActivationModal
				isOpen={isKitModalOpen}
				onClose={() => setIsKitModalOpen(false)}
				printerId={printer.id}
				printerName={printer.name}
				currentKit={kitInfo}
				onSuccess={() => {
					refetchKit();
					queryClient.invalidateQueries({ queryKey: ["printerKit", printer.id] });
					queryClient.invalidateQueries({ queryKey: ["peripherals"] });
				}}
			/>

			<div className="flex justify-end gap-2">
				<Button
					size="sm"
					variant="secondary"
					disabled={isTesting || isSaving || hasChanged || !canSwap}
					onClick={handleTestSwap}
					title={
						hasChanged
							? t("settings.swapPei.saveBeforeTest", "Save changes before testing the macro")
							: !canSwap
								? t("settings.swapPei.printerBusyOrOffline", "Printer is busy or disconnected")
								: t("settings.swapPei.testMacroTooltip", "Test the Swap PEI macro on this printer")
					}
				>
					{isTesting ? (
						<Loader2 className="w-3 h-3 animate-spin mr-1" />
					) : (
						<Send className="w-3 h-3 mr-1" />
					)}
					{t("settings.swapPei.testButton", "Test Swap PEI")}
				</Button>
				<Button
					size="sm"
					disabled={!hasChanged || isSaving || isTesting}
					onClick={() =>
						onSave(localAutoSwap, printer.swap_pei_gcode || "")
					}
				>
					{isSaving ? (
						<Loader2 className="w-3 h-3 animate-spin mr-1" />
					) : (
						<Save className="w-3 h-3 mr-1" />
					)}
					{t("common.saveChanges", "Save Changes")}
				</Button>
			</div>
		</div>
	);
}
