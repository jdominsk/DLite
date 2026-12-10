# Datamak Tutorial

This folder contains a short PPPL-style LaTeX beamer quickstart deck for new users working with the lightweight demo database.

The source is `datamak_quickstart_demo_light.tex`. The build writes the PDF
and LaTeX intermediates locally. If `../presentation/Datamak.pdf` is available,
the build prepends it as an optional introduction.

## What the deck covers

- how to load `gyrokinetic_simulations_demo_light.db`
- what the main Datamak screens are for
- how to inspect workflow status, results, and statistics
- how to report a failure with the support-bundle flow

## Build

From the repository root:

```bash
cd datamak/docs/tutorial
pdflatex -interaction=nonstopmode -halt-on-error datamak_quickstart_demo_light.tex
pdflatex -interaction=nonstopmode -halt-on-error datamak_quickstart_demo_light.tex
```

## Style source

The deck reuses the PPPL-style beamer structure already used in:

- `datamak/docs/AIMLWorkflowManagement/aiml_workflow_management.tex`
