function updateCardIndices(containerSelector, label) {
    const cards = document.querySelectorAll(`${containerSelector} .appliance-card`);
    cards.forEach((card, index) => {
        const chip = card.querySelector(".chip");
        if (chip) {
            chip.textContent = `${label} ${String(index + 1).padStart(2, "0")}`;
        }
    });
}

function createGradient(ctx, colors) {
    const gradient = ctx.createLinearGradient(0, 0, 0, 320);
    colors.forEach((colorStop) => gradient.addColorStop(colorStop.stop, colorStop.color));
    return gradient;
}

function chartOptions() {
    return {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
            legend: {
                labels: {
                    color: "#edf6ff"
                }
            }
        },
        scales: {
            x: {
                ticks: { color: "#cfe4f7" },
                grid: { color: "rgba(255,255,255,0.06)" }
            },
            y: {
                ticks: { color: "#cfe4f7" },
                grid: { color: "rgba(255,255,255,0.06)" }
            }
        }
    };
}

function bindResidentialPresetSelect(scope = document) {
    scope.querySelectorAll(".preset-select").forEach((select) => {
        if (select.dataset.bound === "true") {
            return;
        }

        select.addEventListener("change", () => {
            const option = select.options[select.selectedIndex];
            const watts = option.dataset.watts;
            const card = select.closest(".appliance-card");
            const nameInput = card.querySelector('input[name="appliance_name[]"]');
            const wattInput = card.querySelector('input[name="power_rating[]"]');

            if (option.value !== "Custom") {
                if (nameInput && !nameInput.value.trim()) {
                    nameInput.value = option.value;
                }
                if (wattInput && watts) {
                    wattInput.value = watts;
                }
            }
        });

        select.dataset.bound = "true";
    });
}

function syncRangeValue(input) {
    const valueEl = input.closest(".range-group")?.querySelector(".range-value");
    if (!valueEl) {
        return;
    }
    valueEl.textContent = input.name === "peak_share[]" ? `${input.value}%` : `${input.value}h`;
}

function bindRangeInputs(scope = document) {
    scope.querySelectorAll(".range-input").forEach((input) => {
        if (input.dataset.bound === "true") {
            syncRangeValue(input);
            return;
        }

        input.addEventListener("input", () => syncRangeValue(input));
        syncRangeValue(input);
        input.dataset.bound = "true";
    });
}

function syncDayChipSelection(card) {
    const hidden = card.querySelector(".specific-days-hidden");
    const selected = Array.from(card.querySelectorAll(".day-chip-input:checked")).map((input) => input.value);
    if (hidden) {
        hidden.value = selected.join(",");
    }
}

function setExceptionState(card, enabled) {
    const hidden = card.querySelector(".exception-enabled-state");
    const fields = card.querySelector(".exception-fields");
    if (hidden) {
        hidden.value = enabled ? "1" : "0";
    }
    if (fields) {
        fields.classList.toggle("is-disabled", !enabled);
    }
}

function bindDayChips(card) {
    card.querySelectorAll(".day-chip-input").forEach((input) => {
        if (input.dataset.bound === "true") {
            return;
        }
        input.addEventListener("change", () => syncDayChipSelection(card));
        input.dataset.bound = "true";
    });
    syncDayChipSelection(card);
}

function bindIndustrialCard(card) {
    const toggle = card.querySelector(".exception-toggle");
    if (toggle && toggle.dataset.bound !== "true") {
        toggle.addEventListener("change", () => setExceptionState(card, toggle.checked));
        setExceptionState(card, toggle.checked);
        toggle.dataset.bound = "true";
    }

    bindDayChips(card);
}

function resetSingleCard(card) {
    card.querySelectorAll("input").forEach((input) => {
        if (input.type === "checkbox") {
            input.checked = false;
        } else if (input.type === "range") {
            input.value = input.name === "peak_share[]" ? 55 : 0;
            syncRangeValue(input);
        } else if (input.name === "quantity[]") {
            input.value = 1;
        } else if (input.type !== "hidden") {
            input.value = "";
        }
    });
    card.querySelectorAll("select").forEach((select) => {
        select.selectedIndex = 0;
    });
    setExceptionState(card, false);
    syncDayChipSelection(card);
}

function bindRemoveButtons(scope = document) {
    scope.querySelectorAll(".remove-appliance-btn").forEach((button) => {
        if (button.dataset.bound === "true") {
            return;
        }

        button.addEventListener("click", () => {
            const container = button.closest("#appliance-container, #machine-container");
            const cards = container.querySelectorAll(".appliance-card");
            if (cards.length === 1) {
                resetSingleCard(cards[0]);
                return;
            }

            button.closest(".appliance-card").remove();
            if (document.getElementById("machine-container")) {
                updateCardIndices("#machine-container", "Machine");
            }
            if (document.getElementById("appliance-container")) {
                updateCardIndices("#appliance-container", "Appliance");
            }
        });

        button.dataset.bound = "true";
    });
}

function addResidentialCard() {
    const container = document.getElementById("appliance-container");
    const template = document.getElementById("appliance-template");
    if (!container || !template) {
        return;
    }
    const fragment = template.content.cloneNode(true);
    container.appendChild(fragment);
    const lastCard = container.lastElementChild;
    bindResidentialPresetSelect(container);
    bindIndustrialCard(lastCard);
    bindRangeInputs(lastCard);
    bindRemoveButtons(container);
    updateCardIndices("#appliance-container", "Appliance");
}

function addIndustrialCard() {
    const container = document.getElementById("machine-container");
    const template = document.getElementById("machine-template");
    if (!container || !template) {
        return;
    }
    const fragment = template.content.cloneNode(true);
    container.appendChild(fragment);
    const lastCard = container.lastElementChild;
    bindIndustrialCard(lastCard);
    bindRangeInputs(lastCard);
    bindRemoveButtons(container);
    updateCardIndices("#machine-container", "Machine");
}

function renderSimulationCharts() {
    if (!window.simulationCharts || typeof Chart === "undefined") {
        return;
    }

    const dailyCanvas = document.getElementById("dailyUsageChart");
    const shareCanvas = document.getElementById("applianceShareChart");

    if (dailyCanvas) {
        const dailyCtx = dailyCanvas.getContext("2d");
        new Chart(dailyCtx, {
            type: "line",
            data: {
                labels: window.simulationCharts.dailyLabels,
                datasets: [{
                    label: "Daily Units (kWh)",
                    data: window.simulationCharts.dailyUnits,
                    borderColor: "#4de2c5",
                    backgroundColor: createGradient(dailyCtx, [
                        { stop: 0, color: "rgba(77, 226, 197, 0.35)" },
                        { stop: 1, color: "rgba(77, 226, 197, 0.02)" }
                    ]),
                    fill: true,
                    tension: 0.35,
                    pointRadius: 2
                }]
            },
            options: chartOptions()
        });
    }

    if (shareCanvas) {
        new Chart(shareCanvas.getContext("2d"), {
            type: "doughnut",
            data: {
                labels: window.simulationCharts.applianceLabels,
                datasets: [{
                    data: window.simulationCharts.applianceUnits,
                    backgroundColor: ["#4de2c5", "#ff8f5c", "#8dc8ff", "#f7d56d", "#7de87c", "#f38dff"],
                    borderWidth: 0
                }]
            },
            options: { responsive: true, plugins: { legend: { labels: { color: "#edf6ff" } } } }
        });
    }
}

function renderOptimizationCharts() {
    if (!window.optimizationCharts || typeof Chart === "undefined") {
        return;
    }

    const billCanvas = document.getElementById("billCompareChart");
    const dailyCanvas = document.getElementById("optimizedDailyChart");

    if (billCanvas) {
        new Chart(billCanvas.getContext("2d"), {
            type: "bar",
            data: {
                labels: window.optimizationCharts.billLabels,
                datasets: [{
                    label: "Amount (Rs.)",
                    data: window.optimizationCharts.billValues,
                    backgroundColor: ["#ff8f5c", "#4de2c5", "#8dc8ff"],
                    borderRadius: 12
                }]
            },
            options: chartOptions()
        });
    }

    if (dailyCanvas) {
        new Chart(dailyCanvas.getContext("2d"), {
            type: "line",
            data: {
                labels: window.optimizationCharts.dailyLabels,
                datasets: [
                    {
                        label: "Original Daily Units",
                        data: window.optimizationCharts.originalDailyUnits,
                        borderColor: "#ff8f5c",
                        backgroundColor: "rgba(255, 143, 92, 0.08)",
                        tension: 0.3
                    },
                    {
                        label: "Optimized Daily Units",
                        data: window.optimizationCharts.optimizedDailyUnits,
                        borderColor: "#4de2c5",
                        backgroundColor: "rgba(77, 226, 197, 0.08)",
                        tension: 0.3
                    }
                ]
            },
            options: chartOptions()
        });
    }
}

function renderIndustryCharts() {
    if (!window.industryCharts || typeof Chart === "undefined") {
        return;
    }

    const dailyCanvas = document.getElementById("industryDailyChart");
    const shareCanvas = document.getElementById("industryShareChart");

    if (dailyCanvas) {
        new Chart(dailyCanvas.getContext("2d"), {
            type: "bar",
            data: {
                labels: window.industryCharts.dailyLabels,
                datasets: [
                    { label: "Peak Units", data: window.industryCharts.peakDailyUnits, backgroundColor: "#ff8f5c", borderRadius: 8 },
                    { label: "Off-Peak Units", data: window.industryCharts.offpeakDailyUnits, backgroundColor: "#4de2c5", borderRadius: 8 }
                ]
            },
            options: chartOptions()
        });
    }

    if (shareCanvas) {
        new Chart(shareCanvas.getContext("2d"), {
            type: "doughnut",
            data: {
                labels: window.industryCharts.machineLabels,
                datasets: [{
                    data: window.industryCharts.machineUnits,
                    backgroundColor: ["#4de2c5", "#ff8f5c", "#8dc8ff", "#f7d56d", "#7de87c", "#f38dff", "#58a6ff"],
                    borderWidth: 0
                }]
            },
            options: { responsive: true, plugins: { legend: { labels: { color: "#edf6ff" } } } }
        });
    }
}

function renderIndustryOptimizationCharts() {
    if (!window.industryOptimizationCharts || typeof Chart === "undefined") {
        return;
    }

    const costCanvas = document.getElementById("industryOptimizationCostChart");
    const loadCanvas = document.getElementById("industryOptimizationLoadChart");

    if (costCanvas) {
        new Chart(costCanvas.getContext("2d"), {
            type: "bar",
            data: {
                labels: window.industryOptimizationCharts.billLabels,
                datasets: [{
                    label: "Cost (Rs.)",
                    data: window.industryOptimizationCharts.billValues,
                    backgroundColor: ["#ff8f5c", "#4de2c5", "#8dc8ff"],
                    borderRadius: 12
                }]
            },
            options: chartOptions()
        });
    }

    if (loadCanvas) {
        new Chart(loadCanvas.getContext("2d"), {
            type: "line",
            data: {
                labels: window.industryOptimizationCharts.dailyLabels,
                datasets: [
                    { label: "Original Peak Units", data: window.industryOptimizationCharts.originalPeakUnits, borderColor: "#ff8f5c", tension: 0.3 },
                    { label: "Optimized Peak Units", data: window.industryOptimizationCharts.optimizedPeakUnits, borderColor: "#ffd166", tension: 0.3 },
                    { label: "Original Off-Peak Units", data: window.industryOptimizationCharts.originalOffpeakUnits, borderColor: "#8dc8ff", tension: 0.3 },
                    { label: "Optimized Off-Peak Units", data: window.industryOptimizationCharts.optimizedOffpeakUnits, borderColor: "#4de2c5", tension: 0.3 }
                ]
            },
            options: chartOptions()
        });
    }
}

document.addEventListener("DOMContentLoaded", () => {
    const addResidentialButton = document.getElementById("add-appliance-btn");
    if (addResidentialButton) {
        addResidentialButton.addEventListener("click", addResidentialCard);
    }

    const addMachineButton = document.getElementById("add-machine-btn");
    if (addMachineButton) {
        addMachineButton.addEventListener("click", addIndustrialCard);
    }

    bindResidentialPresetSelect();
    bindRangeInputs();
    bindRemoveButtons();

    document.querySelectorAll(".appliance-card").forEach((card) => {
        bindIndustrialCard(card);
    });

    if (document.getElementById("appliance-container")) {
        updateCardIndices("#appliance-container", "Appliance");
    }
    if (document.getElementById("machine-container")) {
        updateCardIndices("#machine-container", "Machine");
    }

    renderSimulationCharts();
    renderOptimizationCharts();
    renderIndustryCharts();
    renderIndustryOptimizationCharts();
});
