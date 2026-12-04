import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
	ProLicenseProvider,
	useProLicense,
} from "../../contexts/ProLicenseContext";
import { fetchProStatus } from "../../api/beePro";
import { api } from "../../api/client";

vi.mock("../../api/beePro", () => ({
	fetchProStatus: vi.fn(),
	activateLicenseKey: vi.fn(),
	activateTrialLicense: vi.fn(),
}));

vi.mock("../../api/client", () => ({
	api: {
		getPrinters: vi.fn(),
	},
}));

vi.mock("../../contexts/ToastContext", () => ({
	useToast: () => ({ showToast: vi.fn() }),
}));

function Probe() {
	const { isPro, planName, maxPrinters } = useProLicense();
	return (
		<div>
			<span data-testid="isPro">{String(isPro)}</span>
			<span data-testid="planName">{planName}</span>
			<span data-testid="maxPrinters">{String(maxPrinters)}</span>
		</div>
	);
}

function renderWithProvider() {
	const qc = new QueryClient({
		defaultOptions: { queries: { retry: false } },
	});
	return render(
		<QueryClientProvider client={qc}>
			<ProLicenseProvider>
				<Probe />
			</ProLicenseProvider>
		</QueryClientProvider>,
	);
}

describe("ProLicenseContext fleet quota & offline gating", () => {
	beforeEach(() => {
		vi.clearAllMocks();
	});

	it("allows Solo Pro when sidecar is online and fleet has 1 printer", async () => {
		vi.mocked(fetchProStatus).mockResolvedValue({
			sidecar_version: "1.8.5",
			license: {
				is_active: true,
				plan: "solo",
				customer: "Solo Maker",
				max_printers: 1,
				expires_at: 0,
				features: ["skip_objects"],
				message: "Solo active",
			},
			engines: { auto_swap_pei: true, smart_power: true },
		});
		vi.mocked(api.getPrinters).mockResolvedValue([{ id: 1 }] as any);

		renderWithProvider();

		await waitFor(() => {
			expect(screen.getByTestId("isPro").textContent).toBe("true");
		});
	});

	it("locks Pro (isPro=false) when Solo license is used on a 2-printer fleet", async () => {
		vi.mocked(fetchProStatus).mockResolvedValue({
			sidecar_version: "1.8.5",
			license: {
				is_active: true,
				plan: "solo",
				customer: "Solo Maker",
				max_printers: 1,
				expires_at: 0,
				features: ["skip_objects"],
				message: "Solo active",
			},
			engines: { auto_swap_pei: true, smart_power: true },
		});
		vi.mocked(api.getPrinters).mockResolvedValue([{ id: 1 }, { id: 2 }] as any);

		renderWithProvider();

		await waitFor(() => {
			expect(screen.getByTestId("maxPrinters").textContent).toBe("1");
		});
		expect(screen.getByTestId("isPro").textContent).toBe("false");
	});

	it("locks Pro (isPro=false) when BeE PRO sidecar is offline", async () => {
		vi.mocked(fetchProStatus).mockResolvedValue({
			sidecar_version: "Offline",
			license: {
				is_active: false,
				plan: "community",
				customer: "Community Edition",
				max_printers: 0,
				expires_at: 0,
				features: ["basic_monitoring"],
				message: "Offline",
			},
			engines: { auto_swap_pei: false, smart_power: false },
		});
		vi.mocked(api.getPrinters).mockResolvedValue([{ id: 1 }] as any);

		renderWithProvider();

		await waitFor(() => {
			expect(screen.getByTestId("planName").textContent).toBe("Community (Core)");
		});
		expect(screen.getByTestId("isPro").textContent).toBe("false");
	});

	it("allows Hobby Pro (max 5) for a 3-printer fleet", async () => {
		vi.mocked(fetchProStatus).mockResolvedValue({
			sidecar_version: "1.8.5",
			license: {
				is_active: true,
				plan: "hobby",
				customer: "Farm A",
				max_printers: 5,
				expires_at: 0,
				features: ["skip_objects"],
				message: "Hobby active",
			},
			engines: { auto_swap_pei: true, smart_power: true },
		});
		vi.mocked(api.getPrinters).mockResolvedValue([
			{ id: 1 },
			{ id: 2 },
			{ id: 3 },
		] as any);

		renderWithProvider();

		await waitFor(() => {
			expect(screen.getByTestId("isPro").textContent).toBe("true");
		});
	});
});
