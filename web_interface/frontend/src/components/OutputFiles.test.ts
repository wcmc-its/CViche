import { describe, expect, it } from 'vitest'
import { finalDocuments, isFinalDocx, visibleOutputFiles } from './OutputFiles'

const STEP = {
  output_files: JSON.stringify([
    '/o/stage_6_wcm_documents/ABC_wcm.docx',
    '/o/stage_7_doctor/ABC_doctor.json',
    '/o/stage_6_wcm_documents/ABC_wcm_review.docx',
  ]),
}

describe('visibleOutputFiles', () => {
  it('hides stage JSON from a run owner, but lists the review copy (#1591)', () => {
    expect(visibleOutputFiles(STEP, false)).toEqual([
      '/o/stage_6_wcm_documents/ABC_wcm.docx',
      '/o/stage_6_wcm_documents/ABC_wcm_review.docx',
    ])
  })

  it('lists both for admins and staff', () => {
    expect(visibleOutputFiles(STEP, true)).toHaveLength(3)
  })
})

describe('isFinalDocx', () => {
  it('is the finished document, never its review copy, whatever the order', () => {
    const files = ['/o/ABC_wcm_review.docx', '/o/ABC_wcm.docx']
    expect(files.find(isFinalDocx)).toBe('/o/ABC_wcm.docx')
  })

  it('is never the document the automatic repair replaced, which only staff see listed', () => {
    const step = { output_files: JSON.stringify(['/o/ABC_unrepaired.docx', '/o/ABC_wcm.docx']) }
    expect(finalDocuments([step])).toEqual({ docx: 'ABC_wcm.docx', review: null })
    expect(visibleOutputFiles(step, false)).toEqual(['/o/ABC_wcm.docx'])
    expect(visibleOutputFiles(step, true)).toEqual(['/o/ABC_unrepaired.docx', '/o/ABC_wcm.docx'])
  })
})

describe('finalDocuments', () => {
  it('names the document and its review copy by base name (#1589)', () => {
    expect(finalDocuments([{ output_files: undefined }, STEP])).toEqual({ docx: 'ABC_wcm.docx', review: 'ABC_wcm_review.docx' })
  })

  it('finds the review copy the check step lists, whether or not that step corrected the document', () => {
    const written = { output_files: JSON.stringify(['/o/ABC_wcm.docx']) }
    const expected = { docx: 'ABC_wcm.docx', review: 'ABC_wcm_review.docx' }
    expect(finalDocuments([written, { output_files: JSON.stringify(['/o/ABC_wcm_review.docx']) }])).toEqual(expected)
    expect(finalDocuments([written, STEP])).toEqual(expected)
  })

  it('gives no review copy when none was written, and nothing before the document exists', () => {
    expect(finalDocuments([{ output_files: JSON.stringify(['/o/ABC_wcm.docx']) }])).toEqual({ docx: 'ABC_wcm.docx', review: null })
    expect(finalDocuments([{ output_files: 'not json' }])).toBeNull()
  })
})
