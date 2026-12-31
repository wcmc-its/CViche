import { describe, expect, it } from 'vitest'
import { groupStepsIntoPhases, stepRowClass } from './StepSidebar'

describe('stepRowClass', () => {
  it('tints the running step and rings the selected one, so they read differently', () => {
    expect(stepRowClass(false, true)).toContain('bg-primary-50')
    expect(stepRowClass(true, false)).toContain('border-ink')
    expect(stepRowClass(true, false)).not.toContain('bg-primary-50')
    expect(stepRowClass(true, true)).toContain('bg-primary-50')
    expect(stepRowClass(true, true)).toContain('border-ink')
  })
})

describe('groupStepsIntoPhases', () => {
  it('gives the check step a phase of its own, and an older run without it none', () => {
    const steps = ['5d', '6', '7'].map((stage_id, i) => ({ stage_id, step_number: i + 11 }))
    expect(groupStepsIntoPhases(steps).map((p) => p.name)).toEqual(['Enrich', 'Assemble', 'Check'])
    expect(groupStepsIntoPhases(steps.slice(0, 2)).map((p) => p.name)).toEqual(['Enrich', 'Assemble'])
  })
})
