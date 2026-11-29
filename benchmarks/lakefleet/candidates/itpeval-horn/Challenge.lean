namespace Challenge

theorem reference {α : Type} (item : α)
    (ready permitted delivered complete extra : α → Prop)
    (hready : ready item) (hpermitted : permitted item)
    (hdelivered : ready item → permitted item → delivered item)
    (hcomplete : delivered item → complete item) (_hextra : extra item) : complete item := by
  exact hcomplete (hdelivered hready hpermitted)

end Challenge
