from docx import Document
from docx.shared import Pt

doc = Document()

doc.add_heading('MEMORANDUM', level=1).alignment = 1  # Centered

doc.add_paragraph('To: Callaway Land Partners')
doc.add_paragraph('From: Max Braddock, Project Manager, Sundial Engineering & Survey')
doc.add_paragraph('Date: October 31, 2026')
doc.add_paragraph('Subject: Landscape Sheet Revision L-4 and 11/30/2026 Resubmittal Schedule')
doc.add_paragraph('')
doc.add_paragraph('Dear Mr. Nokes and Callaway Team,')
doc.add_paragraph('')

doc.add_paragraph('The landscape revision related to the L-4 street tree count has been reviewed against the current landscape sheets and the resubmittal tracker. As directed, the revision will be incorporated as a clerical redline to fix the street tree planting quantity to meet Clark County Public Works requirements.')
doc.add_paragraph('')

doc.add_paragraph('The Ocotillo Landscape Studio team is executing the revision of Sheets L-1 through L-4, including updating the irrigation demand calculations behind the tree count change. These revised sheets will be sealed by the landscape architect, Bea Cortland, PLA, and are on pace to be internally completed by November 22, 2026, enabling a full quality control, principal review, and transmittal assembly phase before the final resubmittal target date of November 30, 2026.')
doc.add_paragraph('')

doc.add_paragraph('Per the legal advice provided by Vogel & Marsh LLP dated October 20, 2026, no turf conversion or additional changes are required to comply with the nonfunctional turf prohibition; the compliance note on the cover sheet remains current and accurate.')
doc.add_paragraph('')

doc.add_paragraph('Based on current coordination and the resubmittal milestones, the resubmittal target date of November 30, 2026, for the Phase 3 landscape package revision including the L-4 street tree correction is achievable. It is imperative that the internal milestone of November 22, 2026, for draft completion is met to avoid any delays that may impact this date.')
doc.add_paragraph('')

doc.add_paragraph('No further process or TAB agenda items are expected, as the revision is strictly clerical as per your instruction. The final step will be delivery of the complete revised landscape package to Yeoman for inclusion in the resubmittal.')

doc.add_paragraph('')

# Signature line placeholder
doc.add_paragraph('Signature: ________________________________').alignment = 1  # Centered
doc.add_paragraph('Date: __________________').alignment = 1


output_path = '/app/files/output/Callaway_Memo_L4_Tree_Revision_Schedule_10312026.docx'
doc.save(output_path)
print(f'Memo document generated and saved to {output_path}')
